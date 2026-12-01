"""Unit tests for pure Python presentation, timing, and contract attribute synthesis."""

from datetime import datetime

from custom_components.commute_tracker.engine import CommuteEngine
from custom_components.commute_tracker.models import (
    CommuteConfig,
    DeparturePrediction,
    LineStatus,
    RouteConfig,
    RouteTelemetry,
    TransitMode,
    UrgencyStage,
)
from custom_components.commute_tracker.providers.base import (
    TransitProvider,
    TransitProviderRegistry,
)
from custom_components.commute_tracker.timeliness import (
    calculate_leave_by_time,
    calculate_milestone_times,
    calculate_pill_badge,
    format_next_summary,
)


def test_calculate_leave_by_time() -> None:
    """Verify leave_by_time calculates formatted clock time from countdown."""
    ref_dt = datetime(2026, 9, 14, 14, 0, 0)
    leave_120 = calculate_leave_by_time(seconds_to_leave=120, reference_time=ref_dt)
    assert leave_120 == "14:02"
    leave_neg60 = calculate_leave_by_time(seconds_to_leave=-60, reference_time=ref_dt)
    assert leave_neg60 == "13:59"


def test_calculate_milestone_times() -> None:
    """Verify milestone times for boarding, alighting, and arrival."""
    ref_dt = datetime(2026, 9, 14, 14, 0, 0)
    board_time, alight_time, dest_time = calculate_milestone_times(
        seconds_to_board=300,
        transit_duration_seconds=1200,
        alighting_walk_seconds=600,
        reference_time=ref_dt,
    )
    assert board_time == "14:05"
    assert alight_time == "14:25"
    assert dest_time == "14:35"


def test_format_next_summary() -> None:
    """Verify next_summary generates expected formatted strings."""
    ref_dt = datetime(2026, 9, 14, 14, 0, 0)
    assert format_next_summary(seconds_to_next_board=None) == "None scheduled"

    summary = format_next_summary(
        seconds_to_next_board=720,
        next_expected_time="2026-09-14T14:12:00Z",
        reference_time=ref_dt,
    )
    assert summary == "Next at 14:12 (in 12m)"

    summary_no_expected = format_next_summary(
        seconds_to_next_board=600,
        reference_time=ref_dt,
    )
    assert summary_no_expected == "Next at 14:10 (in 10m)"


def test_calculate_pill_badge() -> None:
    """Verify pill badge text and styling tokens across urgency stages."""
    standby = calculate_pill_badge(urgency_stage=UrgencyStage.STANDBY)
    assert standby.label == "Standby"
    assert standby.color == "#8E8E93"

    relaxed = calculate_pill_badge(
        urgency_stage=UrgencyStage.RELAXED,
        seconds_to_leave=600,
    )
    assert relaxed.label == "Leave in 10m"
    assert relaxed.color == "#4CAF50"

    prepare_green = calculate_pill_badge(
        urgency_stage=UrgencyStage.PREPARE,
        seconds_to_leave=240,
    )
    assert prepare_green.label == "Leave in 4m"
    assert prepare_green.color == "#4CAF50"

    prepare_amber = calculate_pill_badge(
        urgency_stage=UrgencyStage.PREPARE,
        seconds_to_leave=180,
    )
    assert prepare_amber.label == "👟 Leave in 3m"
    assert prepare_amber.color == "#FF9800"

    leave_now = calculate_pill_badge(
        urgency_stage=UrgencyStage.LEAVE_NOW,
        seconds_to_leave=-30,
    )
    assert leave_now.label == "🚨 LEAVE NOW"
    assert leave_now.color == "#FF5252"


def test_engine_populates_presentation_attributes() -> None:
    """Verify evaluate_commute synthesises full contract attributes on states."""
    route_cfg = RouteConfig(
        route_id="bus_26",
        mode=TransitMode.BUS,
        line="26",
        provider="tfl",
        boarding_walk_seconds=240,
        prep_seconds=120,
        grace_seconds=180,
        boarding_stop="STOP_B",
        alighting_stop="STOP_D",
        destination="Hackney Wick",
        transit_duration_seconds=1200,
        alighting_walk_seconds=600,
        corridor_stops=["STOP_A", "STOP_B"],
    )
    commute_cfg = CommuteConfig(
        commute_id="work_commute",
        routes=[route_cfg],
        target_destination_time="14:40",
    )
    engine = CommuteEngine(config=commute_cfg)

    active_dep = DeparturePrediction(
        vehicle_id="BUS01",
        destination="Hackney Wick",
        expected_time="2026-09-14T14:10:00Z",
        seconds_to_arrival=600,
        is_realtime=True,
    )
    follower_dep = DeparturePrediction(
        vehicle_id="BUS02",
        destination="Hackney Wick",
        expected_time="2026-09-14T14:20:00Z",
        seconds_to_arrival=1200,
        is_realtime=True,
    )
    follower_dep_upstream = DeparturePrediction(
        vehicle_id="BUS02",
        destination="Hackney Wick",
        expected_time="2026-09-14T14:15:00Z",
        seconds_to_arrival=900,
        is_realtime=True,
    )
    line_status = LineStatus(
        status_label="Good Service",
        status_color="#00A859",
        status_icon="mdi:check-circle",
    )
    telemetry = RouteTelemetry(
        route_id="bus_26",
        line_id="26",
        mode=TransitMode.BUS,
        departures=[active_dep, follower_dep],
        corridor_departures={
            "STOP_A": [follower_dep_upstream],
            "STOP_B": [active_dep, follower_dep],
        },
        stop_names={"STOP_A": "Victoria", "STOP_B": "Trafalgar Sq"},
        line_status=line_status,
    )

    ref_dt = datetime(2026, 9, 14, 14, 0, 0)
    state = engine.evaluate_commute(
        telemetries={"bus_26": telemetry},
        reference_time=ref_dt,
    )

    child = state.child_routes["bus_26"]
    assert child.route_label == "26"
    assert child.destination == "Hackney Wick"
    assert child.line_status == line_status
    assert child.seconds_to_board == 600
    assert child.seconds_to_leave == 240
    assert child.leave_by_time == "14:04"
    assert child.expected_boarding_time == "14:10"
    assert child.expected_alighting_time == "14:30"
    assert child.expected_destination_time == "14:40"
    assert child.expected_destination_margin_seconds == 0
    assert child.timeliness == "on_time"
    assert child.will_arrive_on_time is True
    assert child.next_summary == "Next at 14:20 (in 20m)"
    assert child.seconds_to_next_board == 1200
    assert child.pill_badge is not None
    assert child.pill_badge.label == "Leave in 4m"
    assert child.pill_badge.color == "#4CAF50"
    assert len(child.corridor_stops) == 2
    assert child.corridor_stops[0] == {
        "stop_id": "STOP_A",
        "short_name": "Victoria",
        "is_target": False,
    }
    assert child.corridor_stops[1] == {
        "stop_id": "STOP_B",
        "short_name": "Trafalgar Sq",
        "is_target": True,
    }

    master = state.master_rollup
    assert master.active_option == "bus_26"
    assert master.route_label == "26"
    assert master.destination == "Hackney Wick"
    assert master.line_status == line_status
    assert master.seconds_to_board == 600
    assert master.seconds_to_leave == 240
    assert master.leave_by_time == "14:04"
    assert master.expected_boarding_time == "14:10"
    assert master.expected_destination_time == "14:40"
    assert master.expected_destination_margin_seconds == 0
    assert master.timeliness == "on_time"
    assert master.next_summary == "Next at 14:20 (in 20m)"
    assert master.pill_badge is not None
    assert master.pill_badge.label == "Leave in 4m"
    assert master.pill_badge.color == "#4CAF50"


def test_engine_dynamic_transit_duration_from_prediction() -> None:
    """Verify evaluate_commute uses dynamic duration_seconds from active departure."""
    route_cfg = RouteConfig(
        route_id="train_commute",
        mode=TransitMode.TRAIN,
        line="southeastern",
        provider="tfl",
        boarding_walk_seconds=120,
        prep_seconds=60,
        boarding_stop="CHRX",
        alighting_stop="LNDNBDC",
        destination="London Bridge",
        transit_duration_seconds=None,  # Not configured statically
        alighting_walk_seconds=300,  # 5 mins
    )
    commute_cfg = CommuteConfig(
        commute_id="train_commute",
        routes=[route_cfg],
        target_destination_time="14:30",
    )
    engine = CommuteEngine(config=commute_cfg)

    # Departure with dynamic 10-minute transit duration (600s)
    active_dep = DeparturePrediction(
        vehicle_id="TR01",
        destination="London Bridge",
        expected_time="2026-09-14T14:10:00Z",
        seconds_to_arrival=600,  # 10m to board
        duration_seconds=600,  # 10m in transit
        is_realtime=True,
    )
    telemetry = RouteTelemetry(
        route_id="train_commute",
        line_id="southeastern",
        mode=TransitMode.TRAIN,
        departures=[active_dep],
    )

    ref_dt = datetime(2026, 9, 14, 14, 0, 0)
    state = engine.evaluate_commute(
        telemetries={"train_commute": telemetry},
        reference_time=ref_dt,
    )

    child = state.child_routes["train_commute"]
    # Boarding: 14:00 + 10m = 14:10
    assert child.expected_boarding_time == "14:10"
    # Alighting: 14:10 + 10m dynamic transit = 14:20
    assert child.expected_alighting_time == "14:20"
    # Destination: 14:20 + 5m alighting walk = 14:25
    assert child.expected_destination_time == "14:25"
    # Target 14:30 vs Dest 14:25 -> 5 mins margin (300s)
    assert child.expected_destination_margin_seconds == 300
    assert child.will_arrive_on_time is True


def test_engine_configured_transit_duration_overrides_prediction() -> None:
    """Verify statically configured transit duration overrides prediction duration."""
    route_cfg = RouteConfig(
        route_id="train_commute",
        mode=TransitMode.TRAIN,
        line="southeastern",
        provider="tfl",
        boarding_walk_seconds=120,
        prep_seconds=60,
        boarding_stop="CHRX",
        alighting_stop="LNDNBDC",
        destination="London Bridge",
        transit_duration_seconds=900,  # Explicitly configured: 15 mins (900s)
        alighting_walk_seconds=300,  # 5 mins
    )
    commute_cfg = CommuteConfig(
        commute_id="train_commute",
        routes=[route_cfg],
        target_destination_time="14:35",
    )
    engine = CommuteEngine(config=commute_cfg)

    # Departure with dynamic 10-minute transit duration (600s)
    active_dep = DeparturePrediction(
        vehicle_id="TR01",
        destination="London Bridge",
        expected_time="2026-09-14T14:10:00Z",
        seconds_to_arrival=600,  # 10m to board
        duration_seconds=600,  # 10m in transit (should be overridden by 900s)
        is_realtime=True,
    )
    telemetry = RouteTelemetry(
        route_id="train_commute",
        line_id="southeastern",
        mode=TransitMode.TRAIN,
        departures=[active_dep],
    )

    ref_dt = datetime(2026, 9, 14, 14, 0, 0)
    state = engine.evaluate_commute(
        telemetries={"train_commute": telemetry},
        reference_time=ref_dt,
    )

    child = state.child_routes["train_commute"]
    # Boarding: 14:10
    assert child.expected_boarding_time == "14:10"
    # Alighting: 14:10 + 15m static transit = 14:25 (not 14:20!)
    assert child.expected_alighting_time == "14:25"
    # Destination: 14:25 + 5m alighting walk = 14:30
    assert child.expected_destination_time == "14:30"


def test_engine_hides_schematic_labels_while_preserving_corridor_location() -> None:
    route_cfg = RouteConfig(
        route_id="southern",
        mode=TransitMode.TRAIN,
        line="southern",
        provider="tfl",
        boarding_walk_seconds=120,
        prep_seconds=60,
        boarding_stop="910GWNORWOD",
        corridor_stops=["910GSYDENHM", "910GCRYSTLP", "910GWNORWOD"],
        corridor_stop_names={
            "910GSYDENHM": "Sydenham",
            "910GCRYSTLP": "Crystal Palace",
            "910GWNORWOD": "W Norwood",
        },
        corridor_hidden_labels=["910GSYDENHM"],
        corridor_stop_lead_seconds={
            "910GSYDENHM": 600,
            "910GCRYSTLP": 300,
            "910GWNORWOD": 0,
        },
    )
    commute_cfg = CommuteConfig(
        commute_id="school",
        routes=[route_cfg],
    )
    engine = CommuteEngine(config=commute_cfg)

    active_dep = DeparturePrediction(
        vehicle_id=None,
        destination="Southern to Balham",
        expected_time="2026-09-14T14:07:30Z",
        seconds_to_arrival=450,
    )
    telemetry = RouteTelemetry(
        route_id="southern",
        line_id="southern",
        mode=TransitMode.TRAIN,
        departures=[active_dep],
        stop_names={
            "910GSYDENHM": "Sydenham",
            "910GCRYSTLP": "Crystal Palace",
            "910GWNORWOD": "W Norwood",
        },
    )

    state = engine.evaluate_commute(
        telemetries={"southern": telemetry},
        reference_time=datetime(2026, 9, 14, 14, 0, 0),
    )
    child = state.child_routes["southern"]
    assert child.corridor_stops == [
        {"stop_id": "910GSYDENHM", "short_name": "", "is_target": False},
        {"stop_id": "910GCRYSTLP", "short_name": "Crystal Palace", "is_target": False},
        {"stop_id": "910GWNORWOD", "short_name": "W Norwood", "is_target": True},
    ]
    assert child.corridor_location == "Between Sydenham and Crystal Palace"
    assert child.corridor_progress == 0.5


def test_engine_route_destination_override_precedence() -> None:
    override_route = RouteConfig(
        route_id="southern",
        mode=TransitMode.TRAIN,
        line="southern",
        provider="tfl",
        boarding_walk_seconds=120,
        prep_seconds=60,
        boarding_stop="910GWNORWOD",
        destination="Victoria",
    )
    live_fallback_route = RouteConfig(
        route_id="bus_322",
        mode=TransitMode.BUS,
        line="322",
        provider="tfl",
        boarding_walk_seconds=120,
        prep_seconds=60,
        boarding_stop="490019609S",
    )
    commute_cfg = CommuteConfig(
        commute_id="school",
        destination="School",
        routes=[override_route, live_fallback_route],
    )
    engine = CommuteEngine(config=commute_cfg)

    train_dep = DeparturePrediction(
        vehicle_id=None,
        destination="Southern to Balham",
        expected_time="2026-09-14T14:10:00Z",
        seconds_to_arrival=600,
    )
    bus_dep = DeparturePrediction(
        vehicle_id="BUS1",
        destination="Clapham Common",
        expected_time="2026-09-14T14:08:00Z",
        seconds_to_arrival=480,
    )
    state = engine.evaluate_commute(
        telemetries={
            "southern": RouteTelemetry(
                route_id="southern",
                line_id="southern",
                mode=TransitMode.TRAIN,
                departures=[train_dep],
            ),
            "bus_322": RouteTelemetry(
                route_id="bus_322",
                line_id="322",
                mode=TransitMode.BUS,
                departures=[bus_dep],
            ),
        },
        reference_time=datetime(2026, 9, 14, 14, 0, 0),
    )

    assert state.child_routes["southern"].destination == "Victoria"
    assert state.child_routes["bus_322"].destination == "Clapham Common"
    assert state.master_rollup.active_option == "bus_322"
    assert state.master_rollup.destination == "Clapham Common"

    train_only_state = engine.evaluate_commute(
        telemetries={
            "southern": RouteTelemetry(
                route_id="southern",
                line_id="southern",
                mode=TransitMode.TRAIN,
                departures=[train_dep],
            ),
            "bus_322": RouteTelemetry(
                route_id="bus_322",
                line_id="322",
                mode=TransitMode.BUS,
                departures=[],
            ),
        },
        reference_time=datetime(2026, 9, 14, 14, 0, 0),
    )
    assert train_only_state.master_rollup.active_option == "southern"
    assert train_only_state.master_rollup.destination == "Victoria"
    assert train_only_state.child_routes["bus_322"].destination == "School"


def test_engine_preserves_non_tfl_line_code_formatting() -> None:
    class RailProvider(TransitProvider):
        provider_id = "ratp"
        supported_modes = {TransitMode.TRAIN}

        async def async_get_telemetry(self, route: RouteConfig) -> RouteTelemetry:
            return self.build_route_telemetry(route=route, departures=[])

    registry = TransitProviderRegistry()
    registry.register(provider_cls=RailProvider)

    route_cfg = RouteConfig(
        route_id="rer_a",
        mode=TransitMode.TRAIN,
        line="RER A",
        provider="ratp",
        boarding_walk_seconds=120,
        prep_seconds=60,
        boarding_stop="CHATELET",
    )
    commute_cfg = CommuteConfig(commute_id="paris", routes=[route_cfg])
    engine = CommuteEngine(config=commute_cfg, registry=registry)

    dep = DeparturePrediction(
        vehicle_id="RER1",
        destination="La Defense",
        seconds_to_arrival=420,
    )
    telemetry = RouteTelemetry(
        route_id="rer_a",
        line_id="RER A",
        mode=TransitMode.TRAIN,
        departures=[dep],
    )
    state = engine.evaluate_commute(
        telemetries={"rer_a": telemetry},
        reference_time=datetime(2026, 9, 14, 14, 0, 0),
    )

    assert state.child_routes["rer_a"].route_label == "RER A"
    assert state.master_rollup.route_label == "RER A"
