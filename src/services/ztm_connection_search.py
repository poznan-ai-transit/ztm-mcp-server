from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from heapq import merge

from services.ztm_realtime_delays import RealtimeSnapshot, RealtimeTripUpdate, ZTMRealtimeDelays
from services.ztm_static_schedule import (
    PrecomputedData,
    ServiceConnectionTemplate,
    TransportMode,
    ZTMStaticSchedule,
)


@dataclass(frozen=True, slots=True)
class ConnectionSearchRequest:
    """A request to find journeys between two GTFS stop groups.

    ``departure_time`` is expected to be a naive datetime in the feed's
    local timezone. GTFS service times are interpreted in that same timezone.
    """

    from_group_id: str
    to_group_id: str
    departure_time: datetime
    max_transfers: int = 2
    limit: int = 5


@dataclass(frozen=True, slots=True)
class ConnectionLeg:
    """One continuous ride on a single GTFS trip."""

    trip_id: str
    route_id: str
    route_short_name: str
    transport_mode: TransportMode
    trip_headsign: str
    from_stop_id: str
    from_stop_name: str
    departure_time: datetime
    to_stop_id: str
    to_stop_name: str
    arrival_time: datetime
    realtime: bool = False
    departure_delay_seconds: int | None = None
    arrival_delay_seconds: int | None = None
    scheduled_departure_time: datetime | None = None
    scheduled_arrival_time: datetime | None = None
    vehicle_id: str | None = None


@dataclass(frozen=True, slots=True)
class Connection:
    """A complete journey, potentially consisting of multiple trip legs."""

    from_group_id: str
    from_stop_name: str
    to_group_id: str
    to_stop_name: str
    departure_time: datetime
    arrival_time: datetime
    duration_seconds: int
    transfers: int
    legs: tuple[ConnectionLeg, ...]
    realtime: bool = False


@dataclass(eq=False, slots=True)
class _Label:
    """A reachable-stop label retained during the CSA scan (integer-second timestamps)."""

    stop_id: str
    arrival_secs: int
    last_trip_id: str | None
    previous: _Label | None = None
    service_day: date | None = None
    template: ServiceConnectionTemplate | None = None
    dep_delay_seconds: int | None = None
    arr_delay_seconds: int | None = None
    vehicle_id: str | None = None


# Flat tuple stored in the reusable scan array:
# (dep_rel_secs, arr_rel_secs, service_day, template, dep_delay_seconds, arr_delay_seconds,
# vehicle_id)
_ScanSegment = tuple[
    int,
    int,
    date,
    ServiceConnectionTemplate,
    int | None,
    int | None,
    str | None,
]


def _resolve_stop_delay(
    trip_update: RealtimeTripUpdate,
    stop_sequence: int,
    *,
    is_departure: bool,
) -> tuple[int | None, str]:
    """Return (delay_seconds, schedule_relationship) with GTFS-RT forward propagation."""
    preceding = None
    for update in trip_update.stop_updates:
        if update.stop_sequence == stop_sequence:
            delay = update.departure_delay if is_departure else update.arrival_delay
            if delay is None:
                delay = update.arrival_delay if is_departure else update.departure_delay
            return delay, update.schedule_relationship
        if update.stop_sequence < stop_sequence:
            preceding = update
        else:
            break

    if preceding is None or preceding.schedule_relationship == "NO_DATA":
        return None, "SCHEDULED"

    propagated = (
        preceding.departure_delay
        if preceding.departure_delay is not None
        else preceding.arrival_delay
    )
    return propagated, "SCHEDULED"


class ZTMConnectionSearchService:
    """Search scheduled public-transport connections using GTFS data.

    The service does not own or parse GTFS data. It reads one immutable-by-
    convention ``PrecomputedData`` snapshot from a date-selected
    ``ZTMStaticSchedule`` per search. It never combines records from other feeds.

    Origin, destination, and intermediate transfers are all resolved at the
    ``StopGroup`` level (allowing transfers between any two platforms that share
    the exact same stop name). Returned legs retain the exact physical
    ``stop_id`` for boarding and alighting.
    ``pickup_type`` / ``drop_off_type`` value 1 is treated as prohibited;
    values 2 and 3 are retained because they represent conditional boarding
    or alighting in GTFS rather than an absolute prohibition.
    """

    DEFAULT_MINIMUM_TRANSFER_SECONDS = 0
    DEFAULT_SEARCH_HORIZON_SECONDS = 24 * 60 * 60

    def __init__(
        self,
        schedule: ZTMStaticSchedule,
        *,
        realtime_service: ZTMRealtimeDelays | None = None,
        minimum_transfer_seconds: int = DEFAULT_MINIMUM_TRANSFER_SECONDS,
        search_horizon_seconds: int = DEFAULT_SEARCH_HORIZON_SECONDS,
    ) -> None:
        if minimum_transfer_seconds < 0:
            raise ValueError("minimum_transfer_seconds cannot be negative")
        if search_horizon_seconds <= 0:
            raise ValueError("search_horizon_seconds must be positive")

        self._schedule = schedule
        self._realtime_service = realtime_service
        self._minimum_transfer_seconds = minimum_transfer_seconds
        self._search_horizon_seconds = search_horizon_seconds

    def search_connections(
        self,
        request: ConnectionSearchRequest,
    ) -> list[Connection]:
        """Return up to ``request.limit`` Pareto-optimal journey alternatives.

        Results are ordered by earliest arrival, then fewest transfers,
        then earliest departure. A journey is considered dominated when
        another journey arrives no later and uses no more transfers.
        """
        self._validate_request(request)

        # Published schedules are immutable by convention; retain this feed's data.
        data: PrecomputedData = self._schedule.data

        if request.from_group_id == request.to_group_id:
            return []

        from_group = data.stop_groups_by_id.get(request.from_group_id)
        to_group = data.stop_groups_by_id.get(request.to_group_id)
        if from_group is None or to_group is None:
            return []

        if not from_group.stop_ids or not to_group.stop_ids:
            return []

        # Capture one atomic realtime snapshot for the whole scan.
        rt_snapshot = (
            self._realtime_service.snapshot if self._realtime_service is not None else None
        )

        horizon_secs = self._search_horizon_seconds
        scheduled = self._get_scan_segments(
            data,
            request.departure_time,
            horizon_secs,
            rt_snapshot,
        )

        if not scheduled:
            return []

        # Map each physical platform stop_id to its StopGroup group_id so
        # transfers are permitted between any platforms in the same group.
        stop_to_group: dict[str, str] = {
            stop_id: group_id
            for group_id, group in data.stop_groups_by_id.items()
            for stop_id in group.stop_ids
        }

        min_transfer = self._minimum_transfer_seconds
        to_group_id = to_group.group_id

        # Round-based CSA keyed by group_id, operating purely on integer seconds
        # relative to request.departure_time (0 == request.departure_time).
        previous_round: dict[str, _Label] = {
            from_group.group_id: _Label(
                stop_id=from_group.stop_ids[0],
                arrival_secs=0,
                last_trip_id=None,
            )
        }

        destination_labels: list[_Label] = []
        scan_cutoff_secs = horizon_secs

        for _transfer_round in range(request.max_transfers + 1):
            current_round: dict[str, _Label] = {}

            # Stores the latest position reached on each boarded trip instance.
            onboard: dict[tuple[str, date], _Label] = {}

            for (
                dep_secs,
                arr_secs,
                service_day,
                tpl,
                dep_delay_seconds,
                arr_delay_seconds,
                vehicle_id,
            ) in scheduled:
                if dep_secs > scan_cutoff_secs:
                    break

                trip_id = tpl.trip_id
                trip_instance = (trip_id, service_day)
                state = onboard.get(trip_instance)

                if state is not None:
                    # Continue travelling on the same vehicle (exact physical stop match).
                    if state.stop_id != tpl.departure_stop_id:
                        continue

                    if dep_secs < state.arrival_secs:
                        continue

                    previous_label = state
                else:
                    # Board a new trip using a label from the previous round in the same StopGroup.
                    dep_group_id = stop_to_group.get(tpl.departure_stop_id)
                    if dep_group_id is None:
                        continue

                    previous_label = previous_round.get(dep_group_id)
                    if previous_label is None:
                        continue

                    if tpl.pickup_type == 1:
                        continue

                    earliest_boarding = (
                        previous_label.arrival_secs + min_transfer
                        if previous_label.last_trip_id is not None
                        else previous_label.arrival_secs
                    )

                    if dep_secs < earliest_boarding:
                        continue

                if arr_secs > scan_cutoff_secs:
                    continue

                can_alight = tpl.drop_off_type != 1
                candidate = _Label(
                    stop_id=tpl.arrival_stop_id,
                    arrival_secs=arr_secs,
                    last_trip_id=trip_id,
                    previous=previous_label,
                    service_day=service_day,
                    template=tpl,
                    dep_delay_seconds=dep_delay_seconds,
                    arr_delay_seconds=arr_delay_seconds,
                    vehicle_id=vehicle_id,
                )

                # Remember the passenger's position on this trip,
                # even when alighting is prohibited at this stop.
                onboard[trip_instance] = candidate

                if not can_alight:
                    continue

                arr_group_id = stop_to_group.get(candidate.stop_id)
                if arr_group_id is None:
                    continue

                existing = current_round.get(arr_group_id)
                if existing is None or arr_secs < existing.arrival_secs:
                    current_round[arr_group_id] = candidate

            best_dest = current_round.get(to_group_id)
            if best_dest is not None:
                destination_labels.append(best_dest)
                # Every subsequent round has strictly more transfers, so any
                # non-dominated journey in later rounds must arrive strictly
                # earlier than the best arrival found so far.
                if best_dest.arrival_secs - 1 < scan_cutoff_secs:
                    scan_cutoff_secs = best_dest.arrival_secs - 1

            if not current_round or scan_cutoff_secs < 0:
                break

            previous_round = current_round

        journeys: list[Connection] = []

        for label in destination_labels:
            journey = self._reconstruct_connection(
                data=data,
                from_group_id=from_group.group_id,
                from_stop_name=from_group.stop_name,
                to_group_id=to_group.group_id,
                to_stop_name=to_group.stop_name,
                destination_label=label,
            )
            if journey is not None:
                journeys.append(journey)

        journeys = self._pareto_filter_journeys(journeys)

        journeys.sort(
            key=lambda item: (
                item.arrival_time,
                item.transfers,
                item.departure_time,
            )
        )

        return journeys[: request.limit]

    @staticmethod
    def _validate_request(request: ConnectionSearchRequest) -> None:
        if not request.from_group_id.strip():
            raise ValueError("from_group_id cannot be empty")
        if not request.to_group_id.strip():
            raise ValueError("to_group_id cannot be empty")
        if not isinstance(request.departure_time, datetime):
            raise TypeError("departure_time must be a datetime")
        if request.departure_time.tzinfo is not None:
            raise ValueError(
                "departure_time must be a naive local datetime; "
                "GTFS feed timezone handling belongs at the API boundary"
            )
        if request.max_transfers < 0:
            raise ValueError("max_transfers cannot be negative")
        if request.limit < 1:
            raise ValueError("limit must be at least 1")

    def _get_scan_segments(
        self,
        data: PrecomputedData,
        departure_time: datetime,
        horizon_secs: int,
        rt_snapshot: RealtimeSnapshot | None = None,
    ) -> list[_ScanSegment]:
        """
        Slice each relevant service day's shared template tuple to the search
        window and emit lightweight integer-offset tuples for C-level merging.
        """
        try:
            first_day = departure_time.date() - timedelta(days=data.connection_index_lookback_days)
        except OverflowError:
            first_day = departure_time.date().min

        horizon_end = departure_time + timedelta(seconds=horizon_secs)
        last_day = horizon_end.date()

        # Padding allows slightly delayed trips that were scheduled just before
        # departure_time to still appear in the realtime scan window.
        early_slack_secs = 1800 if rt_snapshot is not None else 0

        daily_lists: list[list[_ScanSegment]] = []
        any_realtime_shift = False
        day = first_day

        while day <= last_day:
            templates = data.connections_by_service_day.get(day)
            if templates:
                day_midnight = datetime(day.year, day.month, day.day)
                day_offset_secs = int((day_midnight - departure_time).total_seconds())
                start_secs = -day_offset_secs - early_slack_secs
                end_secs = horizon_secs - day_offset_secs

                start_idx = bisect_left(
                    templates,
                    start_secs,
                    key=lambda tpl: tpl.departure_secs,
                )
                end_idx = bisect_right(
                    templates,
                    end_secs,
                    lo=start_idx,
                    key=lambda tpl: tpl.departure_secs,
                )

                if start_idx < end_idx:
                    day_segments: list[_ScanSegment] = []
                    for tpl in templates[start_idx:end_idx]:
                        dep_rel = day_offset_secs + tpl.departure_secs
                        arr_rel = day_offset_secs + tpl.arrival_secs
                        dep_delay_seconds: int | None = None
                        arr_delay_seconds: int | None = None
                        vehicle_id: str | None = None

                        if rt_snapshot is not None:
                            key = (tpl.trip_id, day)
                            vehicle_id = rt_snapshot.vehicles_by_trip.get(key)
                            trip_update = rt_snapshot.trips.get(key)
                            if trip_update is not None:
                                if trip_update.trip_schedule_relationship == "CANCELED":
                                    continue

                                dep_delay_seconds, dep_rel_status = _resolve_stop_delay(
                                    trip_update, tpl.departure_sequence, is_departure=True
                                )
                                arr_delay_seconds, arr_rel_status = _resolve_stop_delay(
                                    trip_update, tpl.departure_sequence + 1, is_departure=False
                                )
                                if dep_rel_status == "SKIPPED" or arr_rel_status == "SKIPPED":
                                    continue

                                if dep_delay_seconds is not None:
                                    dep_rel += dep_delay_seconds
                                    any_realtime_shift = True
                                if arr_delay_seconds is not None:
                                    arr_rel += arr_delay_seconds
                                    any_realtime_shift = True

                        # Discard segments that remain before departure_time after applying RT.
                        if dep_rel < 0:
                            continue

                        day_segments.append(
                            (
                                dep_rel,
                                arr_rel,
                                day,
                                tpl,
                                dep_delay_seconds,
                                arr_delay_seconds,
                                vehicle_id,
                            )
                        )

                    if day_segments:
                        daily_lists.append(day_segments)

            day += timedelta(days=1)

        if not daily_lists:
            return []

        merged = daily_lists[0] if len(daily_lists) == 1 else list(merge(*daily_lists))
        if any_realtime_shift:
            merged.sort(key=lambda seg: (seg[0], seg[1], seg[3].trip_id, seg[3].departure_sequence))
        return merged

    def _reconstruct_connection(
        self,
        *,
        data: PrecomputedData,
        from_group_id: str,
        from_stop_name: str,
        to_group_id: str,
        to_stop_name: str,
        destination_label: _Label,
    ) -> Connection | None:
        items: list[tuple[date, ServiceConnectionTemplate, int | None, int | None, str | None]] = []
        label: _Label | None = destination_label

        while label is not None and label.template is not None and label.service_day is not None:
            items.append(
                (
                    label.service_day,
                    label.template,
                    label.dep_delay_seconds,
                    label.arr_delay_seconds,
                    label.vehicle_id,
                )
            )
            label = label.previous

        items.reverse()
        if not items:
            return None

        grouped: list[
            list[tuple[date, ServiceConnectionTemplate, int | None, int | None, str | None]]
        ] = []
        for item in items:
            service_day, tpl = item[0], item[1]
            if (
                grouped
                and grouped[-1][-1][1].trip_id == tpl.trip_id
                and grouped[-1][-1][0] == service_day
                and grouped[-1][-1][1].arrival_stop_id == tpl.departure_stop_id
            ):
                grouped[-1].append(item)
            else:
                grouped.append([item])

        legs: list[ConnectionLeg] = []
        for group in grouped:
            first_day, first, dep_delay_seconds, _, vehicle_id = group[0]
            last_day, last, _, arr_delay_seconds, _ = group[-1]
            trip = data.trips_by_id.get(first.trip_id)
            route = data.routes_by_id[first.route_id]
            from_stop = data.stops_by_id.get(first.departure_stop_id)
            to_stop = data.stops_by_id.get(last.arrival_stop_id)

            if trip is None or from_stop is None or to_stop is None:
                return None

            first_midnight = datetime(first_day.year, first_day.month, first_day.day)
            last_midnight = datetime(last_day.year, last_day.month, last_day.day)

            sched_dep = first_midnight + timedelta(seconds=first.departure_secs)
            sched_arr = last_midnight + timedelta(seconds=last.arrival_secs)
            actual_dep = sched_dep + timedelta(seconds=dep_delay_seconds or 0)
            actual_arr = sched_arr + timedelta(seconds=arr_delay_seconds or 0)

            legs.append(
                ConnectionLeg(
                    trip_id=first.trip_id,
                    route_id=first.route_id,
                    route_short_name=route.route_short_name,
                    transport_mode=route.transport_mode,
                    trip_headsign=trip.trip_headsign,
                    from_stop_id=first.departure_stop_id,
                    from_stop_name=from_stop.stop_name,
                    departure_time=actual_dep,
                    to_stop_id=last.arrival_stop_id,
                    to_stop_name=to_stop.stop_name,
                    arrival_time=actual_arr,
                    realtime=(dep_delay_seconds is not None or arr_delay_seconds is not None),
                    departure_delay_seconds=dep_delay_seconds,
                    arrival_delay_seconds=arr_delay_seconds,
                    scheduled_departure_time=sched_dep,
                    scheduled_arrival_time=sched_arr,
                    vehicle_id=vehicle_id,
                )
            )

        first_departure = legs[0].departure_time
        final_arrival = legs[-1].arrival_time

        return Connection(
            from_group_id=from_group_id,
            from_stop_name=from_stop_name,
            to_group_id=to_group_id,
            to_stop_name=to_stop_name,
            departure_time=first_departure,
            arrival_time=final_arrival,
            duration_seconds=int((final_arrival - first_departure).total_seconds()),
            transfers=max(0, len(legs) - 1),
            legs=tuple(legs),
            realtime=any(leg.realtime for leg in legs),
        )

    @staticmethod
    def _pareto_filter_journeys(
        journeys: list[Connection],
    ) -> list[Connection]:
        """Remove journeys dominated by an earlier-arriving journey with
        no more transfers. Keep distinct journeys with equal metrics.
        """
        result: list[Connection] = []
        for candidate in sorted(
            journeys,
            key=lambda item: (
                item.arrival_time,
                item.transfers,
                item.departure_time,
            ),
        ):
            dominated = any(
                existing.arrival_time <= candidate.arrival_time
                and existing.transfers <= candidate.transfers
                and (
                    existing.arrival_time < candidate.arrival_time
                    or existing.transfers < candidate.transfers
                )
                for existing in result
            )
            if not dominated:
                result.append(candidate)
        return result
