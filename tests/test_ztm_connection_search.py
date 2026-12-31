import copy
from datetime import date, datetime

from google.transit import gtfs_realtime_pb2

from services.ztm_connection_search import (
    ConnectionSearchRequest,
    ZTMConnectionSearchService,
)
from services.ztm_realtime_delays import POZNAN_TZ, ZTMRealtimeDelays
from services.ztm_static_schedule import ZTMStaticSchedule

SERVICE_DAY = date(2026, 6, 1)


class _FakeRepo:
    def __init__(self, schedule: ZTMStaticSchedule) -> None:
        self._schedule = schedule

    def for_date(self, service_day: date) -> ZTMStaticSchedule:
        return self._schedule


def _make_realtime_service(
    schedule: ZTMStaticSchedule,
    *,
    trip_id: str,
    stop_sequence: int = 0,
    arrival_delay: int | None = None,
    departure_delay: int | None = None,
    stop_relationship: str | None = None,
    trip_relationship: str | None = None,
    vehicle_id: str | None = None,
) -> ZTMRealtimeDelays:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.timestamp = int(datetime(2026, 6, 1, 5, 30, tzinfo=POZNAN_TZ).timestamp())

    entity = feed.entity.add()
    entity.id = "rt-1"
    tu = entity.trip_update
    tu.timestamp = feed.header.timestamp
    tu.trip.trip_id = trip_id
    tu.trip.route_id = "R1"
    tu.trip.start_date = SERVICE_DAY.strftime("%Y%m%d")

    if vehicle_id is not None:
        tu.vehicle.id = vehicle_id

    if trip_relationship is not None:
        tu.trip.schedule_relationship = gtfs_realtime_pb2.TripDescriptor.ScheduleRelationship.Value(
            trip_relationship
        )

    if arrival_delay is not None or departure_delay is not None or stop_relationship is not None:
        stu = tu.stop_time_update.add()
        stu.stop_sequence = stop_sequence
        if arrival_delay is not None:
            stu.arrival.delay = arrival_delay
        if departure_delay is not None:
            stu.departure.delay = departure_delay
        if stop_relationship is not None:
            stu.schedule_relationship = (
                gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.ScheduleRelationship.Value(
                    stop_relationship
                )
            )

    rt = ZTMRealtimeDelays(_FakeRepo(schedule))
    snapshot = rt._build_snapshot(feed)
    with rt._snapshot_lock:
        rt._snapshot = snapshot
    return rt


def _group_id(schedule: ZTMStaticSchedule, stop_name: str) -> str:
    return next(g.group_id for g in schedule.get_all_stop_groups() if g.stop_name == stop_name)


def test_direct_connection(sample_schedule, search_service):
    request = ConnectionSearchRequest(
        from_group_id=_group_id(sample_schedule, "Rynek"),
        to_group_id=_group_id(sample_schedule, "Żabinko"),
        departure_time=datetime(2026, 6, 1, 5, 30),
        max_transfers=0,
    )

    results = search_service.search_connections(request)

    assert len(results) == 1

    journey = results[0]

    assert journey.transfers == 0
    assert len(journey.legs) == 1
    assert journey.legs[0].trip_id == "T1"
    assert journey.legs[0].departure_time == datetime(2026, 6, 1, 5, 38)
    assert journey.legs[0].arrival_time == datetime(2026, 6, 1, 5, 43)


def test_trip_departure_already_passed(sample_schedule, search_service):
    request = ConnectionSearchRequest(
        from_group_id=_group_id(sample_schedule, "Rynek"),
        to_group_id=_group_id(sample_schedule, "Żabinko"),
        departure_time=datetime(2026, 6, 1, 5, 39),
        max_transfers=0,
    )

    results = search_service.search_connections(request)

    # T1 has already left. T2 is an overnight trip at 25:30.
    assert all(leg.trip_id != "T1" for journey in results for leg in journey.legs)


def test_direct_connection_not_found_when_transfers_disabled(
    sample_schedule,
    search_service,
):
    request = ConnectionSearchRequest(
        from_group_id=_group_id(sample_schedule, "Rynek"),
        to_group_id=_group_id(sample_schedule, "Dworzec"),
        departure_time=datetime(2026, 6, 1, 5, 30),
        max_transfers=0,
    )

    results = search_service.search_connections(request)

    assert results == []


def test_connection_with_one_transfer(sample_schedule, search_service):
    request = ConnectionSearchRequest(
        from_group_id=_group_id(sample_schedule, "Rynek"),
        to_group_id=_group_id(sample_schedule, "Dworzec"),
        departure_time=datetime(2026, 6, 1, 5, 30),
        max_transfers=1,
    )

    results = search_service.search_connections(request)

    assert results

    journey = results[0]

    assert journey.transfers == 1
    assert len(journey.legs) == 2

    assert journey.legs[0].trip_id == "T1"
    assert journey.legs[0].from_stop_id == "S1"
    assert journey.legs[0].to_stop_id == "S2"

    assert journey.legs[1].trip_id == "T3"
    assert journey.legs[1].from_stop_id == "S2"
    assert journey.legs[1].to_stop_id == "S3"

    assert journey.legs[0].arrival_time <= journey.legs[1].departure_time


def test_connection_with_two_transfers(multi_transfer_schedule, multi_transfer_search_service):
    request = ConnectionSearchRequest(
        from_group_id=_group_id(multi_transfer_schedule, "Rynek"),
        to_group_id=_group_id(multi_transfer_schedule, "Pętla"),
        departure_time=datetime(2026, 6, 1, 5, 30),
        max_transfers=2,
    )

    results = multi_transfer_search_service.search_connections(request)

    assert len(results) == 1
    assert results[0].transfers == 2
    assert [leg.trip_id for leg in results[0].legs] == ["T1", "T3", "T4"]


def test_faster_transfer_beats_slower_direct_with_cutoff(
    multi_transfer_schedule,
    multi_transfer_search_service,
):
    request = ConnectionSearchRequest(
        from_group_id=_group_id(multi_transfer_schedule, "Rynek"),
        to_group_id=_group_id(multi_transfer_schedule, "Dworzec"),
        departure_time=datetime(2026, 6, 1, 5, 30),
        max_transfers=2,
    )

    results = multi_transfer_search_service.search_connections(request)

    # T1+T3 (06:20, 1 transfer) arrives earlier; T_SLOW (06:45, 0 transfers) has fewer transfers.
    # T_NO_DROP (06:30, 0 transfers) dominates T_SLOW, so T_SLOW is filtered out.
    assert len(results) == 2
    assert results[0].transfers == 1
    assert results[0].arrival_time == datetime(2026, 6, 1, 6, 20)
    assert results[1].transfers == 0
    assert results[1].arrival_time == datetime(2026, 6, 1, 6, 30)


def test_drop_off_prohibited_blocks_transfer_but_allows_riding_through(
    multi_transfer_schedule,
    multi_transfer_search_service,
):
    # T_NO_DROP has drop_off_type=1 at S2, so it cannot be used to transfer to T3 at S2;
    # passenger must stay aboard T_NO_DROP until S3 (06:30).
    results = multi_transfer_search_service.search_connections(
        ConnectionSearchRequest(
            from_group_id=_group_id(multi_transfer_schedule, "Rynek"),
            to_group_id=_group_id(multi_transfer_schedule, "Dworzec"),
            departure_time=datetime(2026, 6, 1, 5, 30),
            max_transfers=1,
        )
    )

    direct_no_drop = next(r for r in results if r.transfers == 0)
    assert [leg.trip_id for leg in direct_no_drop.legs] == ["T_NO_DROP"]
    assert direct_no_drop.arrival_time == datetime(2026, 6, 1, 6, 30)


def test_minimum_transfer_seconds_enforced(sample_schedule):
    # T1 arrives at S2 at 05:43, T3 departs S2 at 06:10 (27 min = 1620s gap)
    tight_ok = ZTMConnectionSearchService(schedule=sample_schedule, minimum_transfer_seconds=1620)
    too_tight = ZTMConnectionSearchService(schedule=sample_schedule, minimum_transfer_seconds=1621)

    request = ConnectionSearchRequest(
        from_group_id=_group_id(sample_schedule, "Rynek"),
        to_group_id=_group_id(sample_schedule, "Dworzec"),
        departure_time=datetime(2026, 6, 1, 5, 30),
        max_transfers=1,
    )

    assert len(tight_ok.search_connections(request)) == 1
    assert too_tight.search_connections(request) == []


def test_same_origin_and_destination(sample_schedule, search_service):
    rynek_group = _group_id(sample_schedule, "Rynek")
    request = ConnectionSearchRequest(
        from_group_id=rynek_group,
        to_group_id=rynek_group,
        departure_time=datetime(2026, 6, 1, 5, 30),
    )

    assert search_service.search_connections(request) == []


def test_overnight_trip(sample_schedule, search_service):
    request = ConnectionSearchRequest(
        from_group_id=_group_id(sample_schedule, "Rynek"),
        to_group_id=_group_id(sample_schedule, "Żabinko"),
        departure_time=datetime(2026, 6, 2, 1, 0),
        max_transfers=0,
    )

    results = search_service.search_connections(request)

    assert results

    journey = next(result for result in results if result.legs[0].trip_id == "T2")

    assert journey.legs[0].departure_time == datetime(2026, 6, 2, 1, 30)
    assert journey.legs[0].arrival_time == datetime(2026, 6, 2, 1, 35)


def test_transfer_across_platforms_in_same_stop_group(sample_gtfs):
    """T1 arrives at S2 ('Żabinko'); T3 departs from S2B (also named 'Żabinko')."""
    gtfs = copy.deepcopy(sample_gtfs)
    gtfs["stops"].append(
        {
            "stop_id": "S2B",
            "stop_code": "002B",
            "stop_name": "Żabinko",
            "stop_lat": "52.4105",
            "stop_lon": "16.9405",
            "zone_id": "A",
        }
    )
    for st in gtfs["stop_times"]:
        if st["trip_id"] == "T3" and st["stop_id"] == "S2":
            st["stop_id"] = "S2B"

    schedule = ZTMStaticSchedule.load(gtfs)
    service = ZTMConnectionSearchService(schedule=schedule)

    results = service.search_connections(
        ConnectionSearchRequest(
            from_group_id=_group_id(schedule, "Rynek"),
            to_group_id=_group_id(schedule, "Dworzec"),
            departure_time=datetime(2026, 6, 1, 5, 30),
            max_transfers=1,
        )
    )

    assert len(results) == 1
    journey = results[0]
    assert journey.transfers == 1
    assert journey.legs[0].to_stop_id == "S2"
    assert journey.legs[1].from_stop_id == "S2B"


# ---------------------------------------------------------------------------
# Realtime overlay tests
# ---------------------------------------------------------------------------


def test_realtime_delay_updates_times_and_vehicle_id(sample_schedule):
    rt = _make_realtime_service(
        sample_schedule,
        trip_id="T1",
        stop_sequence=0,
        arrival_delay=120,
        vehicle_id="3011",
    )
    service = ZTMConnectionSearchService(schedule=sample_schedule, realtime_service=rt)

    results = service.search_connections(
        ConnectionSearchRequest(
            from_group_id=_group_id(sample_schedule, "Rynek"),
            to_group_id=_group_id(sample_schedule, "Żabinko"),
            departure_time=datetime(2026, 6, 1, 5, 30),
            max_transfers=0,
        )
    )

    assert len(results) == 1
    journey = results[0]
    assert journey.realtime is True

    leg = journey.legs[0]
    assert leg.trip_id == "T1"
    assert leg.realtime is True
    assert leg.departure_delay_seconds == 120
    assert leg.arrival_delay_seconds == 120
    assert leg.scheduled_departure_time == datetime(2026, 6, 1, 5, 38)
    assert leg.scheduled_arrival_time == datetime(2026, 6, 1, 5, 43)
    assert leg.departure_time == datetime(2026, 6, 1, 5, 40)
    assert leg.arrival_time == datetime(2026, 6, 1, 5, 45)
    assert leg.vehicle_id == "3011"


def test_realtime_cancelled_trip_is_excluded(sample_schedule):
    rt = _make_realtime_service(
        sample_schedule,
        trip_id="T1",
        trip_relationship="CANCELED",
    )
    service = ZTMConnectionSearchService(schedule=sample_schedule, realtime_service=rt)

    results = service.search_connections(
        ConnectionSearchRequest(
            from_group_id=_group_id(sample_schedule, "Rynek"),
            to_group_id=_group_id(sample_schedule, "Dworzec"),
            departure_time=datetime(2026, 6, 1, 5, 30),
            max_transfers=1,
        )
    )

    assert results == []


def test_realtime_skipped_stop_blocks_segment(sample_schedule):
    rt = _make_realtime_service(
        sample_schedule,
        trip_id="T1",
        stop_sequence=0,
        stop_relationship="SKIPPED",
    )
    service = ZTMConnectionSearchService(schedule=sample_schedule, realtime_service=rt)

    results = service.search_connections(
        ConnectionSearchRequest(
            from_group_id=_group_id(sample_schedule, "Rynek"),
            to_group_id=_group_id(sample_schedule, "Żabinko"),
            departure_time=datetime(2026, 6, 1, 5, 30),
            max_transfers=0,
        )
    )

    assert all(leg.trip_id != "T1" for journey in results for leg in journey.legs)


def test_realtime_delay_breaks_transfer(sample_schedule):
    # T1 scheduled to arrive at S2 at 05:43, T3 departs S2 at 06:10 (27 min gap).
    # Delay T1 by 30 min (1800s) -> arrives at 06:13, missing T3.
    rt = _make_realtime_service(
        sample_schedule,
        trip_id="T1",
        stop_sequence=0,
        arrival_delay=1800,
    )
    service = ZTMConnectionSearchService(schedule=sample_schedule, realtime_service=rt)

    results = service.search_connections(
        ConnectionSearchRequest(
            from_group_id=_group_id(sample_schedule, "Rynek"),
            to_group_id=_group_id(sample_schedule, "Dworzec"),
            departure_time=datetime(2026, 6, 1, 5, 30),
            max_transfers=1,
        )
    )

    assert results == []
