"""Transport for London (TfL) transit provider implementation."""

import asyncio
import urllib.parse
import zoneinfo
from collections.abc import Sequence
from datetime import datetime, timezone
from functools import partial
from typing import Any, ClassVar

from custom_components.commute_tracker.corridor import (
    find_target_branch,
    slice_upstream_corridor,
)
from custom_components.commute_tracker.models import (
    CorridorStop,
    DeparturePrediction,
    LineStatus,
    RouteConfig,
    RouteTelemetry,
    TransitMode,
)
from custom_components.commute_tracker.providers.base import (
    UNKNOWN_LINE_STATUS,
    HttpAdaptorMixin,
    TransitProvider,
)

TFL_API_BASE_URL = "https://api.tfl.gov.uk"
LONDON_TIMEZONE = zoneinfo.ZoneInfo("Europe/London")
MAX_STOP_SEARCH_RESULTS = 25

TFL_MODE_SLUGS: dict[TransitMode, str] = {
    TransitMode.BUS: "bus",
    TransitMode.TRAIN: "national-rail",
    TransitMode.TUBE: "tube",
    TransitMode.TRAM: "tram",
}

TFL_CANCELLED_STATUSES = {
    "Suspended",
    "Planned Closure",
    "Service Closed",
}

TFL_DELAYED_STATUSES = {
    "Severe Delays",
    "Part Suspended",
    "Part Closure",
    "Reduced Service",
    "Minor Delays",
}

SEVERITY_MAPPINGS: dict[str, tuple[str, str]] = {
    "Good Service": ("#00A859", "mdi:check-circle"),
    "Minor Delays": ("#FFAE42", "mdi:alert-circle"),
    "Part Suspended": ("#E65100", "mdi:alert-octagon"),
    "Severe Delays": ("#DC241F", "mdi:alert-octagon"),
    "Suspended": ("#DC241F", "mdi:close-octagon"),
    "Part Closure": ("#E65100", "mdi:alert-octagon"),
    "Planned Closure": ("#757575", "mdi:close-circle"),
    "Special Service": ("#1976D2", "mdi:information"),
    "Reduced Service": ("#FFAE42", "mdi:alert-circle"),
    "Service Closed": ("#212121", "mdi:power-off"),
    "Unknown": ("#757575", "mdi:help-circle"),
}


def clean_stop_name(raw_name: str) -> str:
    """Normalise verbose TfL station names into clean concise display labels.

    :param raw_name: Raw station name string from TfL API.
    :return: Cleaned concise stop name label.
    """
    name = raw_name
    for suffix in (
        " Underground Station",
        " Rail Station",
        " Station",
        " Stn  / Parliament Square",
        " Stn  / Trafalgar Square",
        " Parade",
    ):
        if suffix in name:
            name = name.replace(suffix, "")
    cleaned = name.strip()
    if cleaned == "Charing Cross" or "Trafalgar Square" in cleaned:
        return "Trafalgar Sq"
    return cleaned


def _parse_datetime(iso_str: str) -> datetime:
    """Parse ISO datetime string into UTC datetime object."""
    clean_str = iso_str.replace("Z", "+00:00")
    dt = datetime.fromisoformat(clean_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LONDON_TIMEZONE)
    return dt.astimezone(timezone.utc)


def _sanitise_monotonic_leads(
    corridor_stops: list[str],
    raw_leads: dict[str, int],
    target_id: str,
) -> dict[str, int]:
    """Keep strictly decreasing positive upstream lead seconds ending at 0."""
    cleaned: dict[str, int] = {}
    prev_sec: int | None = None
    for sid in corridor_stops[:-1]:
        sec = raw_leads.get(sid)
        if sec is None or sec <= 0:
            continue
        if prev_sec is not None and sec >= prev_sec:
            continue
        cleaned[sid] = sec
        prev_sec = sec
    if cleaned:
        cleaned[target_id] = 0
    return cleaned


class TfLTransitProvider(TransitProvider, HttpAdaptorMixin):
    """Transit provider for TfL Unified API using the Adaptor pattern."""

    provider_id: ClassVar[str] = "tfl"
    base_url: ClassVar[str] = TFL_API_BASE_URL
    credential_fields: ClassVar[tuple[str, ...]] = ("app_id", "app_key")
    supported_modes: ClassVar[set[TransitMode]] = {
        TransitMode.BUS,
        TransitMode.TRAIN,
        TransitMode.TUBE,
        TransitMode.TRAM,
    }

    def get_default_params(self) -> dict[str, Any]:
        """Return TfL query authentication parameters when configured."""
        params: dict[str, Any] = {}
        for key in self.credential_fields:
            val = self._kwargs.get(key)
            if val is not None and str(val).strip():
                params[key] = val
        return params

    def clean_stop_name(self, raw_name: str) -> str:
        """Normalise verbose TfL station names into clean concise display labels."""
        return clean_stop_name(raw_name=raw_name)

    def format_route_label(self, line: str, mode: TransitMode) -> str:
        """Preserve numeric bus identifiers and title-case named TfL lines."""
        if mode == TransitMode.BUS:
            return line
        return line.title()

    def parse_location_progress(
        self,
        departure: DeparturePrediction,
        corridor_stops: list[str],
        stop_names: dict[str, str],
        at_stop_threshold_seconds: int = 45,
    ) -> tuple[str, float] | None:
        """Parse TfL currentLocation text into corridor label and progress."""
        if not departure.location:
            return None
        loc = departure.location
        if not corridor_stops:
            return loc, 0.0

        loc_lower = loc.lower()
        matching_indices = [
            idx
            for idx, sid in enumerate(corridor_stops)
            if (stop_names.get(sid) or sid).strip().lower() in loc_lower
        ]
        has_live_keyword = any(
            kw in loc_lower
            for kw in ("at ", "approaching", "arriving", "left ", "between")
        )
        is_static_target_only = (
            len(corridor_stops) > 1
            and matching_indices == [len(corridor_stops) - 1]
            and departure.seconds_to_arrival > at_stop_threshold_seconds
            and not has_live_keyword
        )
        if is_static_target_only:
            return None
        if matching_indices:
            max_idx = max(matching_indices)
            if "between" in loc_lower:
                return loc, max(0.0, float(max_idx) - 0.5)
            return loc, float(matching_indices[0])
        return loc, 0.0

    @property
    def stop_code_guidance(self) -> str:
        """Guidance for TfL users on finding station names and stop codes."""
        return (
            "Enter a station name (e.g. 'Victoria', 'Oxford Circus'), "
            "a stop with letter (e.g. 'Victoria Station (Stop C)'), "
            "or the 5-digit bus stop SMS code found on the physical bus stop sign. "
            "You can also look up 7-character stop codes on tfl.gov.uk."
        )

    def adapt_line_status(
        self,
        raw_payload: Any,
        mode: TransitMode = TransitMode.BUS,
    ) -> LineStatus:
        """Adapt raw TfL line status payload into normalised LineStatus.

        :param raw_payload: List of line status entities or single line object.
        :param mode: Transit mode.
        :return: Normalised LineStatus instance.
        """
        if isinstance(raw_payload, list) and raw_payload:
            line_data: dict[str, Any] = raw_payload[0]
        elif isinstance(raw_payload, dict):
            line_data = raw_payload
        else:
            line_data = {}

        statuses = line_data.get("lineStatuses", [])
        if not statuses:
            return UNKNOWN_LINE_STATUS

        active_status = next(
            (
                s
                for s in statuses
                if any(vp.get("isNow", False) for vp in s.get("validityPeriods", []))
            ),
            statuses[0],
        )

        label = active_status.get("statusSeverityDescription", "Unknown")
        reason = active_status.get("reason") or active_status.get("disruption", {}).get(
            "description"
        )
        color, icon = SEVERITY_MAPPINGS.get(label, SEVERITY_MAPPINGS["Unknown"])
        is_cancelled = label in TFL_CANCELLED_STATUSES
        is_delayed = label in TFL_DELAYED_STATUSES

        return LineStatus(
            status_label=label,
            status_color=color,
            status_icon=icon,
            detail=reason,
            is_delayed=is_delayed,
            is_cancelled=is_cancelled,
        )

    def adapt_departures(
        self,
        raw_payload: Any,
        target_stop: str | None = None,
        line_id: str | None = None,
        boarding_stop: str | None = None,
        alighting_stop: str | None = None,
        **kwargs: Any,
    ) -> list[DeparturePrediction]:
        """Adapt TfL bus, tube, or tram arrival predictions targeting a specific stop.

        :param raw_payload: List of Prediction entities.
        :param target_stop: Target boarding stop identifier (NaPTAN).
        :param line_id: Optional line identifier filter (e.g. '26', 'central').
        :param boarding_stop: Optional boarding stop identifier (alias for target_stop).
        :param alighting_stop: Optional alighting stop identifier for calculating
            journey duration.
        :return: Ordered list of DeparturePrediction objects.
        """
        if not isinstance(raw_payload, list):
            return []

        effective_target = (
            boarding_stop if boarding_stop is not None else (target_stop or "")
        )
        if not effective_target:
            return []

        alighting_lookup: dict[str, int] = {}
        if alighting_stop:
            clean_alight = self.clean_stop_name(raw_name=alighting_stop).lower()
            for item in raw_payload:
                if not isinstance(item, dict):
                    continue
                v_id = item.get("vehicleId")
                tts_raw = item.get("timeToStation")
                if not v_id or tts_raw is None:
                    continue
                try:
                    tts_val = int(tts_raw)
                except ValueError, TypeError:
                    continue

                item_naptan = item.get("naptanId")
                item_station = self.clean_stop_name(
                    raw_name=str(item.get("stationName", ""))
                ).lower()
                if item_naptan == alighting_stop or item_station == clean_alight:
                    if v_id not in alighting_lookup or tts_val < alighting_lookup[v_id]:
                        alighting_lookup[v_id] = tts_val

        clean_target = self.clean_stop_name(raw_name=effective_target).lower()
        predictions: list[DeparturePrediction] = []

        for item in raw_payload:
            if not isinstance(item, dict):
                continue
            naptan = item.get("naptanId")
            item_station = self.clean_stop_name(
                raw_name=str(item.get("stationName", ""))
            ).lower()
            if naptan != effective_target and item_station != clean_target:
                continue

            if (
                line_id
                and item.get("lineId") != line_id
                and item.get("lineName") != line_id
            ):
                continue

            tts = int(item.get("timeToStation", 0))
            vehicle_id = item.get("vehicleId")

            duration_seconds: int | None = None
            if vehicle_id and vehicle_id in alighting_lookup:
                alighting_tts = alighting_lookup[vehicle_id]
                if alighting_tts > tts:
                    duration_seconds = alighting_tts - tts

            prediction = DeparturePrediction(
                vehicle_id=vehicle_id,
                destination=item.get("destinationName", ""),
                expected_time=item.get("expectedArrival"),
                seconds_to_arrival=tts,
                platform_or_bay=item.get("platformName"),
                is_realtime=True,
                location=item.get("currentLocation", ""),
                duration_seconds=duration_seconds,
            )
            predictions.append(prediction)

        predictions.sort(key=lambda p: p.seconds_to_arrival)
        return predictions

    def adapt_journey(
        self,
        raw_payload: Any,
        origin: str,
        destination: str,
        reference_time_iso: str | None = None,
    ) -> list[DeparturePrediction]:
        """Adapt TfL journey results into DeparturePredictions.

        :param raw_payload: ItineraryResult JSON payload.
        :param origin: Boarding stop identifier.
        :param destination: Alighting stop identifier.
        :param reference_time_iso: Optional reference snapshot timestamp.
        :return: Ordered list of DeparturePrediction objects.
        """
        if not isinstance(raw_payload, dict):
            return []

        journeys = raw_payload.get("journeys", [])
        predictions: list[DeparturePrediction] = []

        ref_dt = (
            _parse_datetime(reference_time_iso)
            if reference_time_iso
            else datetime.now(timezone.utc)
        )

        for journey in journeys:
            start_iso = journey.get("startDateTime")
            if not start_iso:
                continue

            start_dt = _parse_datetime(start_iso)
            seconds_to_departure = int((start_dt - ref_dt).total_seconds())

            if seconds_to_departure < -120:
                continue

            legs = journey.get("legs", [])
            destination_name = ""
            first_leg = legs[0] if legs else None
            if first_leg:
                destination_name = first_leg.get("instruction", {}).get("summary", "")

            duration_seconds: int | None = None
            if (
                first_leg
                and isinstance(first_leg.get("duration"), (int, float))
                and first_leg["duration"] > 0
            ):
                duration_seconds = int(first_leg["duration"] * 60)
            elif (
                isinstance(journey.get("duration"), (int, float))
                and journey["duration"] > 0
            ):
                duration_seconds = int(journey["duration"] * 60)
            else:
                arr_iso = (
                    (first_leg.get("arrivalTime") or first_leg.get("arrivalDateTime"))
                    if first_leg
                    else None
                )
                if not arr_iso:
                    arr_iso = journey.get("arrivalDateTime")
                if arr_iso:
                    try:
                        arr_dt = _parse_datetime(arr_iso)
                        calc_dur = int((arr_dt - start_dt).total_seconds())
                        if calc_dur > 0:
                            duration_seconds = calc_dur
                    except Exception:
                        pass

            prediction = DeparturePrediction(
                vehicle_id=None,
                destination=destination_name,
                expected_time=start_iso,
                seconds_to_arrival=max(0, seconds_to_departure),
                platform_or_bay=None,
                is_realtime=False,
                location="",
                duration_seconds=duration_seconds,
            )
            predictions.append(prediction)

        predictions.sort(key=lambda p: p.seconds_to_arrival)
        return predictions

    def adapt_stop_names(self, raw_payload: Any) -> dict[str, str]:
        """Extract cleaned station names from TfL arrival predictions.

        :param raw_payload: List of Prediction entities.
        :return: Mapping of NaPTAN to cleaned display label.
        """
        names: dict[str, str] = {}
        if not isinstance(raw_payload, list):
            return names
        for item in raw_payload:
            if isinstance(item, dict):
                sid = item.get("naptanId")
                name = item.get("stationName")
                if sid and name and sid not in names:
                    names[sid] = self.clean_stop_name(raw_name=name)
        return names

    async def async_fetch_line_arrivals(self, line_id: str, mode: TransitMode) -> Any:
        """Fetch arrival predictions across an entire line via TfL API.

        :param line_id: Line identifier (e.g. '26', 'central').
        :param mode: Transit mode.
        :return: Decoded JSON response.
        """
        return await self.async_fetch_json(f"Line/{line_id}/Arrivals")

    async def async_fetch_line_status(self, line_id: str, mode: TransitMode) -> Any:
        """Fetch operational line status via TfL API.

        :param line_id: Line identifier.
        :param mode: Transit mode.
        :return: Decoded JSON response.
        """
        return await self.async_fetch_json(f"Line/{line_id}/Status")

    async def async_fetch_route_sequence(
        self, line_id: str, direction: str = "all"
    ) -> Any:
        """Fetch route sequence via TfL API.

        :param line_id: Line identifier (e.g. '73', 'victoria').
        :param direction: 'all', 'inbound', or 'outbound'.
        :return: Decoded JSON response.
        """
        return await self.async_fetch_json(f"Line/{line_id}/Route/Sequence/{direction}")

    async def async_validate_line(self, line_id: str, mode: TransitMode) -> bool:
        """Validate whether a line identifier is recognised by TfL."""
        cache_key = f"tfl_valid_line_{line_id}_{mode.value}"

        async def _check() -> bool:
            try:
                data = await self.async_fetch_route_sequence(
                    line_id=line_id, direction="all"
                )
                if isinstance(data, dict) and data.get("lineId"):
                    return True
                if isinstance(data, list) and len(data) > 0:
                    return True
                status_data = await self.async_fetch_line_status(
                    line_id=line_id, mode=mode
                )
                if isinstance(status_data, list) and len(status_data) > 0:
                    return True
                return False
            except Exception:
                return False

        return await self.async_cached_fetch(cache_key=cache_key, fetch_callable=_check)

    def parse_route_sequences(
        self, sequence_payload: dict[str, Any] | list[Any]
    ) -> list[list[CorridorStop]]:
        """Parse raw TfL route sequence payload into normalised branches."""
        if not sequence_payload:
            return []

        raw_sequences: list[dict[str, Any]] = []
        if isinstance(sequence_payload, dict):
            raw_sequences = [
                s
                for s in sequence_payload.get("stopPointSequences", [])
                if isinstance(s, dict)
            ]
        elif isinstance(sequence_payload, list):
            raw_sequences = [s for s in sequence_payload if isinstance(s, dict)]

        branches: list[list[CorridorStop]] = []
        for seq in raw_sequences:
            raw_stops = seq.get("stopPoint", [])
            if not isinstance(raw_stops, list):
                continue
            branch: list[CorridorStop] = []
            for st in raw_stops:
                if not isinstance(st, dict):
                    continue
                sid = str(st.get("id") or st.get("naptanId") or "").strip()
                if not sid:
                    continue
                raw_name = str(
                    st.get("name")
                    or st.get("commonName")
                    or st.get("stationName")
                    or sid
                ).strip()
                branch.append(
                    CorridorStop(
                        id=sid,
                        name=self.clean_stop_name(raw_name=raw_name),
                    )
                )
            if branch:
                branches.append(branch)
        return branches

    async def async_validate_stop(
        self,
        line_id: str,
        stop_id_or_name: str,
        mode: TransitMode,
    ) -> tuple[bool, str | None, str | None]:
        """Validate whether a stop is recognised along a line in TfL."""
        try:
            seq_data = await self.async_fetch_route_sequence(
                line_id=line_id, direction="all"
            )
            branches = self.parse_route_sequences(sequence_payload=seq_data)
            stops = slice_upstream_corridor(
                sequences=branches,
                boarding_stop=stop_id_or_name,
            )
            if stops:
                target_stop = stops[-1]
                return True, target_stop.id, target_stop.name
            return False, None, None
        except Exception:
            return False, None, None

    async def async_fetch_timetable(
        self, line_id: str, from_stop_id: str
    ) -> dict[str, Any] | None:
        """Fetch scheduled timetable for a line from an origin stop point."""
        cache_key = f"tfl_timetable_{line_id}_{from_stop_id}"

        async def _fetch() -> dict[str, Any] | None:
            try:
                raw = await self.async_fetch_json(
                    endpoint_or_url=f"Line/{line_id}/Timetable/{from_stop_id}"
                )
                if isinstance(raw, dict):
                    return raw
                return None
            except Exception:
                return None

        result = await self.async_cached_fetch(
            cache_key=cache_key,
            fetch_callable=_fetch,
            cache_none=False,
        )
        if isinstance(result, dict):
            return result
        return None

    @staticmethod
    def _extract_interval_lead_times(
        intervals: list[dict[str, Any]],
        target_query: str,
        from_stop_id: str | None = None,
    ) -> dict[str, int] | None:
        """Extract lead seconds to target stop from a single interval sequence."""
        target_entry = next(
            (
                item
                for item in intervals
                if str(item.get("stopId", "")).strip().lower() == target_query
            ),
            None,
        )
        if target_entry is None:
            return None

        target_arr = float(target_entry.get("timeToArrival", 0.0))
        leads = {
            str(item.get("stopId", "")).strip(): int(
                round((target_arr - float(item.get("timeToArrival", 0.0))) * 60)
            )
            for item in intervals
            if float(item.get("timeToArrival", 0.0)) <= target_arr
        }
        if from_stop_id:
            clean_origin = from_stop_id.strip()
            if clean_origin and clean_origin not in leads:
                leads[clean_origin] = int(round(target_arr * 60))
        return leads

    def parse_timetable_lead_times(
        self,
        timetable_payload: dict[str, Any] | None,
        boarding_stop_id: str,
        from_stop_id: str | None = None,
    ) -> dict[str, int]:
        """Extract scheduled travel lead times from timetable station intervals."""
        if not isinstance(timetable_payload, dict):
            return {}

        timetable = timetable_payload.get("timetable", {})
        routes = timetable.get("routes", [])
        target_query = boarding_stop_id.strip().lower()

        for route in routes:
            for interval_set in route.get("stationIntervals", []):
                leads = self._extract_interval_lead_times(
                    intervals=interval_set.get("intervals", []),
                    target_query=target_query,
                    from_stop_id=from_stop_id,
                )
                if leads is not None:
                    return leads
        return {}

    async def _async_fetch_timetable_leads(
        self,
        line_id: str,
        origin_id: str,
        target_id: str,
        corridor_stops: list[str],
    ) -> dict[str, int] | None:
        """Fetch timetable lead seconds matching the configured corridor stops."""
        timetable_data = await self.async_fetch_timetable(
            line_id=line_id,
            from_stop_id=origin_id,
        )
        if timetable_data is None:
            return None
        raw_leads = self.parse_timetable_lead_times(
            timetable_payload=timetable_data,
            boarding_stop_id=target_id,
            from_stop_id=origin_id,
        )
        corridor_set = {sid.strip().upper(): sid for sid in corridor_stops}
        matched: dict[str, int] = {}
        for sid, sec in raw_leads.items():
            canonical = corridor_set.get(sid.strip().upper())
            if canonical is not None:
                matched[canonical] = sec
        return matched

    async def async_get_corridor_lead_times(
        self,
        line_id: str,
        corridor_stops: list[str],
        boarding_stop: str | None = None,
    ) -> dict[str, int]:
        """Fetch and cache scheduled lead seconds across a configured corridor."""
        if len(corridor_stops) < 2:
            return {}

        origin_id = corridor_stops[0].strip()
        target_id = (boarding_stop or corridor_stops[-1]).strip()
        if not origin_id or not target_id:
            return {}

        corridor_sig = "_".join(sid.strip().upper() for sid in corridor_stops)
        cache_key = (
            f"tfl_corridor_leads_{line_id.strip().lower()}_"
            f"{corridor_sig}_{target_id.upper()}"
        )

        result = await self.async_cached_fetch(
            cache_key=cache_key,
            fetch_callable=partial(
                self._async_fetch_timetable_leads,
                line_id=line_id,
                origin_id=origin_id,
                target_id=target_id,
                corridor_stops=list(corridor_stops),
            ),
            ttl_seconds=3600.0,
            cache_none=False,
        )
        matched = dict(result) if isinstance(result, dict) else {}

        missing_upstream = [sid for sid in corridor_stops[:-1] if sid not in matched]
        if missing_upstream:
            durations = await asyncio.gather(
                *(
                    self._async_fetch_journey_duration_seconds(
                        origin=sid, destination=target_id
                    )
                    for sid in missing_upstream
                )
            )
            for sid, dur_sec in zip(missing_upstream, durations, strict=True):
                if dur_sec is not None and dur_sec > 0:
                    matched[sid] = dur_sec

        return _sanitise_monotonic_leads(
            corridor_stops=corridor_stops,
            raw_leads=matched,
            target_id=target_id,
        )

    async def _async_fetch_journey_duration_uncached(
        self, origin: str, destination: str
    ) -> int | None:
        """Fetch shortest positive National Rail journey duration in seconds."""
        try:
            payload = await self.async_fetch_journey(
                origin=origin,
                destination=destination,
                mode=TransitMode.TRAIN,
            )
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None

        durations_min: list[float] = []
        for journey in payload.get("journeys", []):
            if not isinstance(journey, dict):
                continue
            raw_dur = journey.get("duration")
            if isinstance(raw_dur, (int, float)) and raw_dur > 0:
                durations_min.append(float(raw_dur))
                continue
            legs = journey.get("legs", [])
            if legs and isinstance(legs[0], dict):
                leg_dur = legs[0].get("duration")
                if isinstance(leg_dur, (int, float)) and leg_dur > 0:
                    durations_min.append(float(leg_dur))
        if not durations_min:
            return None
        return int(round(min(durations_min) * 60))

    async def _async_fetch_journey_duration_seconds(
        self, origin: str, destination: str
    ) -> int | None:
        """Fetch and cache rail travel duration between two stop IDs."""
        clean_origin = origin.strip()
        clean_dest = destination.strip()
        if not clean_origin or not clean_dest:
            return None
        cache_key = f"tfl_journey_dur_{clean_origin.upper()}_{clean_dest.upper()}"
        result = await self.async_cached_fetch(
            cache_key=cache_key,
            fetch_callable=partial(
                self._async_fetch_journey_duration_uncached,
                origin=clean_origin,
                destination=clean_dest,
            ),
            ttl_seconds=3600.0,
            cache_none=False,
        )
        return int(result) if isinstance(result, int) and result > 0 else None

    async def _async_fetch_stop_search(
        self, query: str, mode: TransitMode | None
    ) -> list[CorridorStop]:
        """Query TfL StopPoint Search API and adapt results into CorridorStops."""
        encoded = urllib.parse.quote(query, safe="")
        params = (
            {"modes": TFL_MODE_SLUGS[mode]}
            if mode is not None and mode in TFL_MODE_SLUGS
            else None
        )
        try:
            payload = await self.async_fetch_json(
                endpoint_or_url=f"StopPoint/Search/{encoded}",
                params=params,
            )
        except Exception:
            return []
        if not isinstance(payload, dict):
            return []

        results: list[CorridorStop] = []
        seen: set[str] = set()
        for match in payload.get("matches", []):
            if not isinstance(match, dict):
                continue
            sid = str(match.get("id") or match.get("icsId") or "").strip()
            if not sid or sid.upper() in seen:
                continue
            seen.add(sid.upper())
            raw_name = str(match.get("name") or sid).strip()
            results.append(
                CorridorStop(
                    id=sid,
                    name=self.clean_stop_name(raw_name=raw_name),
                )
            )
            if len(results) >= MAX_STOP_SEARCH_RESULTS:
                break
        return results

    async def async_search_stops(
        self,
        query: str,
        line_id: str | None = None,
        mode: TransitMode | None = None,
    ) -> list[CorridorStop]:
        """Search candidate stops along a TfL line or via StopPoint Search."""
        clean_query = query.strip()
        if not clean_query:
            return []
        query_lower = clean_query.lower()

        if line_id and line_id.strip():
            try:
                seq_data = await self.async_fetch_route_sequence(
                    line_id=line_id.strip(), direction="all"
                )
                branches = self.parse_route_sequences(sequence_payload=seq_data)
            except Exception:
                branches = []

            line_matches: list[CorridorStop] = []
            seen_ids: set[str] = set()
            for branch in branches:
                for stop in branch:
                    norm_id = stop.id.strip().upper()
                    if norm_id in seen_ids:
                        continue
                    if stop.id.strip().lower() == query_lower:
                        return [stop]
                    if (
                        query_lower in stop.id.lower()
                        or query_lower in stop.name.lower()
                    ):
                        seen_ids.add(norm_id)
                        line_matches.append(stop)
            if line_matches:
                return line_matches[:MAX_STOP_SEARCH_RESULTS]

        mode_slug = TFL_MODE_SLUGS.get(mode, "all") if mode is not None else "all"
        cache_key = f"tfl_stop_search_{mode_slug}_{query_lower}"
        cached = await self.async_cached_fetch(
            cache_key=cache_key,
            fetch_callable=partial(
                self._async_fetch_stop_search,
                query=clean_query,
                mode=mode,
            ),
            ttl_seconds=3600.0,
            cache_none=False,
        )
        return list(cached) if isinstance(cached, list) else []

    async def _async_fetch_stop_name(self, stop_id: str) -> str | None:
        """Fetch and clean a stop display name from TfL StopPoint API."""
        try:
            payload = await self.async_fetch_json(
                endpoint_or_url=f"StopPoint/{stop_id}"
            )
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        raw_name = payload.get("commonName") or payload.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return None
        return self.clean_stop_name(raw_name=raw_name)

    async def _async_resolve_single_stop_name(self, stop_id: str) -> str | None:
        """Resolve and cache a single stop's cleaned display name."""
        cache_key = f"tfl_stop_name_{stop_id.upper()}"
        name = await self.async_cached_fetch(
            cache_key=cache_key,
            fetch_callable=partial(self._async_fetch_stop_name, stop_id=stop_id),
            ttl_seconds=3600.0,
            cache_none=False,
        )
        return name if isinstance(name, str) and name else None

    async def async_resolve_stop_names(self, stop_ids: Sequence[str]) -> dict[str, str]:
        """Resolve stop identifiers to cleaned TfL display names concurrently."""
        unique_sids: list[str] = []
        seen: set[str] = set()
        for sid in stop_ids:
            clean_sid = sid.strip()
            if clean_sid and clean_sid not in seen:
                seen.add(clean_sid)
                unique_sids.append(clean_sid)
        if not unique_sids:
            return {}

        names = await asyncio.gather(
            *(self._async_resolve_single_stop_name(stop_id=sid) for sid in unique_sids)
        )
        return {
            sid: name
            for sid, name in zip(unique_sids, names, strict=True)
            if name is not None
        }

    async def _async_annotate_scheduled_branch(
        self,
        line_id: str,
        branch: Sequence[CorridorStop],
        target_stop_id: str,
    ) -> list[CorridorStop]:
        """Fetch timetable and annotate branch stops with scheduled lead seconds."""
        if not branch:
            return []

        timetable_data = await self.async_fetch_timetable(
            line_id=line_id,
            from_stop_id=branch[0].id,
        )
        lead_times = self.parse_timetable_lead_times(
            timetable_payload=timetable_data,
            boarding_stop_id=target_stop_id,
            from_stop_id=branch[0].id,
        )
        if not lead_times:
            return list(branch)

        return [
            CorridorStop(
                id=s.id,
                name=s.name,
                is_target=s.is_target,
                scheduled_lead_seconds=lead_times.get(s.id),
            )
            for s in branch
        ]

    async def async_get_corridor_stops(
        self,
        line_id: str,
        boarding_stop: str,
        mode: TransitMode = TransitMode.BUS,
        direction: str = "all",
        target_time_window_seconds: int | None = None,
        alighting_stop: str | None = None,
    ) -> list[CorridorStop]:
        """Discover and order upstream corridor stops leading to the boarding stop."""
        cache_key = (
            f"tfl_corridor_{line_id}_{boarding_stop}_{alighting_stop or ''}_"
            f"{direction}_{target_time_window_seconds}"
        )

        async def _fetch() -> list[CorridorStop]:
            seq_data = await self.async_fetch_route_sequence(
                line_id=line_id, direction=direction
            )
            branches = self.parse_route_sequences(sequence_payload=seq_data)
            match = find_target_branch(
                sequences=branches,
                target_query=boarding_stop,
                alighting_query=alighting_stop,
            )
            if match is None:
                return []

            target_branch, target_idx = match
            target_stop = target_branch[target_idx]

            annotated_branch = await self._async_annotate_scheduled_branch(
                line_id=line_id,
                branch=target_branch,
                target_stop_id=target_stop.id,
            )

            window = (
                None
                if mode in {TransitMode.TRAIN, TransitMode.TUBE}
                else target_time_window_seconds
            )
            fallback_seconds_per_stop = (
                150 if mode in {TransitMode.TUBE, TransitMode.TRAIN} else 120
            )
            return slice_upstream_corridor(
                sequences=[annotated_branch],
                boarding_stop=target_stop.id,
                target_time_window_seconds=window,
                seconds_per_stop=fallback_seconds_per_stop,
            )

        return await self.async_cached_fetch(
            cache_key=cache_key,
            fetch_callable=_fetch,
        )

    async def async_fetch_journey(
        self, origin: str, destination: str, mode: TransitMode
    ) -> Any:
        """Fetch rail journeys between stations via TfL JourneyPlanner API.

        :param origin: Origin station code.
        :param destination: Destination station code.
        :param mode: Transit mode.
        :return: Decoded JSON response.
        """
        endpoint = (
            f"Journey/JourneyResults/{origin}/to/{destination}"
            "?mode=national-rail&journeyPreference=LeastInterchange"
        )
        return await self.async_fetch_json(endpoint)

    async def async_get_telemetry(self, route: RouteConfig) -> RouteTelemetry:
        """Fetch and return route telemetry via TfL API.

        :param route: RouteConfig instance.
        :return: RouteTelemetry instance.
        """
        line_status = await self.async_get_line_status(
            line_id=route.line, mode=route.mode
        )

        if route.mode in {TransitMode.BUS, TransitMode.TUBE, TransitMode.TRAM}:
            cache_key = f"tfl_arrivals_{route.mode.value.lower()}_{route.line}"

            async def _fetch_arrivals() -> list[dict[str, Any]]:
                try:
                    data = await self.async_fetch_line_arrivals(
                        line_id=route.line, mode=route.mode
                    )
                    return data if isinstance(data, list) else []
                except Exception:
                    return []

            raw_arrivals = await self.async_cached_fetch(
                cache_key=cache_key, fetch_callable=_fetch_arrivals
            )
            target_stop = route.boarding_stop or ""
            departures = self.adapt_departures(
                raw_payload=raw_arrivals,
                target_stop=target_stop,
                line_id=route.line,
                boarding_stop=route.boarding_stop,
                alighting_stop=route.alighting_stop,
            )

            corridor_departures: dict[str, list[DeparturePrediction]] = {}
            for sid in route.corridor_stops:
                corridor_departures[sid] = self.adapt_departures(
                    raw_payload=raw_arrivals,
                    target_stop=sid,
                    line_id=route.line,
                    boarding_stop=sid,
                    alighting_stop=route.alighting_stop,
                )

            stop_names = self.adapt_stop_names(raw_payload=raw_arrivals)

            if route.boarding_stop and route.boarding_stop not in stop_names:
                stop_names[route.boarding_stop] = self.clean_stop_name(
                    route.boarding_stop
                )
            for sid in route.corridor_stops:
                if sid not in stop_names:
                    stop_names[sid] = self.clean_stop_name(sid)

            stop_lead_seconds: dict[str, int] = {}
            if len(route.corridor_stops) >= 2 and not route.corridor_stop_lead_seconds:
                stop_lead_seconds = await self.async_get_corridor_lead_times(
                    line_id=route.line,
                    corridor_stops=route.corridor_stops,
                    boarding_stop=route.boarding_stop,
                )

            return self.build_route_telemetry(
                route=route,
                departures=departures,
                line_status=line_status,
                corridor_departures=corridor_departures,
                stop_names=stop_names,
                stop_lead_seconds=stop_lead_seconds,
            )

        if route.mode == TransitMode.TRAIN:
            from_stop = route.boarding_stop or ""
            to_stop = route.alighting_stop or ""
            cache_key = f"tfl_journey_{from_stop}_{to_stop}"

            async def _fetch_journey() -> dict[str, Any]:
                try:
                    data = await self.async_fetch_journey(
                        origin=from_stop, destination=to_stop, mode=route.mode
                    )
                    return data if isinstance(data, dict) else {}
                except Exception:
                    return {}

            journey_data = await self.async_cached_fetch(
                cache_key=cache_key, fetch_callable=_fetch_journey
            )
            departures = self.adapt_journey(
                raw_payload=journey_data,
                origin=from_stop,
                destination=to_stop,
            )

            stop_names = {}
            candidate_sids: list[str] = list(route.corridor_stops)
            if route.boarding_stop and route.boarding_stop not in candidate_sids:
                candidate_sids.append(route.boarding_stop)
            if route.alighting_stop and route.alighting_stop not in candidate_sids:
                candidate_sids.append(route.alighting_stop)

            unresolved_sids: list[str] = []
            for sid in candidate_sids:
                custom = (route.corridor_stop_names or {}).get(sid)
                if custom and custom.strip():
                    stop_names[sid] = custom.strip()
                else:
                    unresolved_sids.append(sid)

            if unresolved_sids:
                resolved_names = await self.async_resolve_stop_names(
                    stop_ids=unresolved_sids
                )
                for sid in unresolved_sids:
                    stop_names[sid] = resolved_names.get(
                        sid, self.clean_stop_name(raw_name=sid)
                    )

            stop_lead_seconds = {}
            if len(route.corridor_stops) >= 2 and not route.corridor_stop_lead_seconds:
                stop_lead_seconds = await self.async_get_corridor_lead_times(
                    line_id=route.line,
                    corridor_stops=route.corridor_stops,
                    boarding_stop=route.boarding_stop,
                )

            return self.build_route_telemetry(
                route=route,
                departures=departures,
                line_status=line_status,
                corridor_departures={},
                stop_names=stop_names,
                active_vehicle_id=None,
                stop_lead_seconds=stop_lead_seconds,
            )

        raise NotImplementedError(f"Mode {route.mode} not supported by TfL provider")
