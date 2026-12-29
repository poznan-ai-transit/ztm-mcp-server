"""Tests for the object-based static-GTFS schedule store (ZTMStaticSchedule)."""

from __future__ import annotations

import threading
from datetime import date

import pytest

from services.ztm_static_schedule import ZTMStaticSchedule


def test_constructor_creates_independent_schedules():
    first = ZTMStaticSchedule()
    second = ZTMStaticSchedule()
    assert first is not second
    assert first.data is not second.data


def _loaded(sample_gtfs) -> ZTMStaticSchedule:
    return ZTMStaticSchedule.load(sample_gtfs)


def test_load_builds_indexes(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    assert [stop.stop_id for stop in schedule.get_all_stops()] == ["S1", "S2", "S3"]
    assert [route.route_id for route in schedule.get_all_routes()] == ["R1", "R2"]
    assert schedule.feed_info is not None
    assert schedule.feed_info.publisher_name == "ZTM Poznań"


def test_available_date_range_uses_feed_metadata_without_changing_previous_feed(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    assert schedule.available_date_range == (date(2026, 6, 1), date(2026, 6, 30))

    sample_gtfs["feed_info"][0].update(feed_start_date="20260610", feed_end_date="20260620")
    reloaded = ZTMStaticSchedule.load(sample_gtfs)
    assert reloaded.available_date_range == (date(2026, 6, 10), date(2026, 6, 20))
    assert schedule.available_date_range == (date(2026, 6, 1), date(2026, 6, 30))


def test_available_date_range_falls_back_to_calendar_and_added_exceptions(sample_gtfs):
    sample_gtfs["feed_info"] = []
    sample_gtfs["calendar_dates"] = [
        {"service_id": "EXTRA", "date": "20260531", "exception_type": "1"},
        {"service_id": "EXTRA", "date": "20260703", "exception_type": "1"},
        {"service_id": "REMOVED", "date": "20260801", "exception_type": "2"},
    ]
    schedule = _loaded(sample_gtfs)
    assert schedule.available_date_range == (date(2026, 5, 31), date(2026, 7, 3))


def test_validate_date_range_accepts_inclusive_boundaries(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    schedule.validate_date_range(date(2026, 6, 1), date(2026, 6, 30))


@pytest.mark.parametrize(
    "start,end",
    [
        (date(2026, 5, 31), date(2026, 6, 1)),
        (date(2026, 6, 30), date(2026, 7, 1)),
        (date(2026, 6, 15), date(2026, 6, 14)),
    ],
)
def test_validate_date_range_rejects_outside_or_reversed_ranges(sample_gtfs, start, end):
    schedule = _loaded(sample_gtfs)
    with pytest.raises(ValueError, match="Supported date range: 2026-06-01 to 2026-06-30"):
        schedule.validate_date_range(start, end)


def test_validate_date_range_rejects_unavailable_schedule():
    schedule = ZTMStaticSchedule()
    with pytest.raises(ValueError, match="no available date range"):
        schedule.validate_date_range(date(2026, 6, 15))


def test_load_keeps_existing_feed_and_builds_independent_indexes(sample_gtfs):
    schedule = ZTMStaticSchedule.load(sample_gtfs)

    alt_gtfs = {
        **sample_gtfs,
        "stops": [
            {**sample_gtfs["stops"][0], "stop_id": "X1", "stop_name": "Alt Stop 1"},
            {**sample_gtfs["stops"][1], "stop_id": "X2", "stop_name": "Alt Stop 2"},
        ],
        "routes": [
            {**sample_gtfs["routes"][0], "route_id": "RX", "route_long_name": "Alt Route"},
        ],
        "trips": [
            {**sample_gtfs["trips"][0], "trip_id": "TX", "route_id": "RX"},
        ],
        "stop_times": [
            {**sample_gtfs["stop_times"][0], "trip_id": "TX", "stop_id": "X1"},
            {
                **sample_gtfs["stop_times"][1],
                "trip_id": "TX",
                "stop_id": "X2",
                "stop_sequence": "1",
            },
        ],
    }

    reloaded = ZTMStaticSchedule.load(alt_gtfs)

    assert schedule is not reloaded
    assert [stop.stop_id for stop in schedule.get_all_stops()] == ["S1", "S2", "S3"]
    assert [route.route_id for route in schedule.get_all_routes()] == ["R1", "R2"]
    assert [stop.stop_id for stop in reloaded.get_all_stops()] == ["X1", "X2"]
    assert [route.route_id for route in reloaded.get_all_routes()] == ["RX"]
    assert [time.stop_id for time in reloaded.data.stop_times_by_trip["TX"]] == ["X1", "X2"]


def test_concurrent_loads_produce_independent_consistent_feeds(sample_gtfs):
    feed_a = sample_gtfs
    feed_b = {
        **sample_gtfs,
        "stops": [
            {**sample_gtfs["stops"][0], "stop_id": "Y1", "stop_name": "Feed B 1"},
            {**sample_gtfs["stops"][1], "stop_id": "Y2", "stop_name": "Feed B 2"},
        ],
        "routes": [
            {**sample_gtfs["routes"][0], "route_id": "RB", "route_long_name": "Feed B Route"},
        ],
        "trips": [
            {**sample_gtfs["trips"][0], "trip_id": "TB", "route_id": "RB"},
        ],
        "stop_times": [
            {**sample_gtfs["stop_times"][0], "trip_id": "TB", "stop_id": "Y1"},
            {
                **sample_gtfs["stop_times"][1],
                "trip_id": "TB",
                "stop_id": "Y2",
                "stop_sequence": "1",
            },
        ],
    }

    start = threading.Barrier(3)
    loaded = []

    def loader(feed: dict) -> None:
        start.wait()
        for _ in range(20):
            loaded.append(ZTMStaticSchedule.load(feed))

    threads = [threading.Thread(target=loader, args=(feed,)) for feed in (feed_a, feed_b)]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join()

    assert len(loaded) == 40
    assert len({id(schedule) for schedule in loaded}) == 40
    for schedule in loaded:
        stop_ids = {stop.stop_id for stop in schedule.get_all_stops()}
        route_ids = {route.route_id for route in schedule.get_all_routes()}
        assert (stop_ids, route_ids) in [
            ({"S1", "S2", "S3"}, {"R1", "R2"}),
            ({"Y1", "Y2"}, {"RB"}),
        ]


def test_empty_collection_getters_return_empty_lists():
    schedule = ZTMStaticSchedule()
    assert schedule.get_all_stops() == []
    assert schedule.get_all_routes() == []
    assert schedule.get_all_stop_groups() == []
    assert schedule.get_stop("nope") is None
    assert schedule.get_stop_group("nope") is None
    assert schedule.get_stops_for_group("nope") == []
    assert schedule.get_route("nope") is None
    assert schedule.get_routes_for_stop("nope") == []
    assert schedule.get_route_summary("nope") is None


def test_get_stop_and_route_by_id(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    assert schedule.get_stop("S2").stop_name == "Żabinko"
    assert schedule.get_route("R1").route_long_name == "Łęczyca"


def test_load_orders_trip_stops_by_sequence(sample_gtfs):
    sample_gtfs["stop_times"].reverse()
    schedule = _loaded(sample_gtfs)
    times = schedule.data.stop_times_by_trip["T1"]
    assert [time.stop_id for time in times] == ["S1", "S2"]


def test_load_rejects_arrival_after_departure_at_same_stop(sample_gtfs):
    first = sample_gtfs["stop_times"][0]
    first.update(arrival_time="05:39:00", departure_time="05:38:00")

    with pytest.raises(ValueError, match=r"Trip 'T1': arrival after departure at stop 'S1'"):
        _loaded(sample_gtfs)


def test_load_rejects_negative_travel_time_in_stop_sequence_order(sample_gtfs):
    second = sample_gtfs["stop_times"][1]
    second.update(arrival_time="05:37:00", departure_time="05:37:00")
    sample_gtfs["stop_times"].reverse()

    with pytest.raises(
        ValueError, match=r"Trip 'T1': departure at stop 'S1'.*arrival at stop 'S2'"
    ):
        _loaded(sample_gtfs)


@pytest.mark.parametrize("arrival", ["23:58:00", "24:03:00"])
def test_load_accepts_equal_times_and_travel_past_midnight(sample_gtfs, arrival):
    first, second = sample_gtfs["stop_times"][:2]
    first.update(arrival_time="23:58:00", departure_time="23:58:00")
    second.update(arrival_time=arrival, departure_time=arrival)

    schedule = _loaded(sample_gtfs)

    assert len(schedule.data.stop_times_by_trip["T1"]) == 2


def test_get_routes_for_stop(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    assert {route.route_id for route in schedule.get_routes_for_stop("S2")} == {"R1", "R2"}


def test_get_stop_sequence_for_route(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    assert [stop.stop_name for stop in schedule.get_stop_sequence_for_route("R1", 0)] == [
        "Rynek",
        "Żabinko",
    ]


def test_fuzzy_search_stops_normalizes_names(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    hits = schedule.fuzzy_search_stops(" ŻABINKO ")
    assert hits[0].stop.stop_id == "S2"
    assert hits[0].score == 1.0


def test_fuzzy_search_stops_handles_partial_match(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    hits = schedule.fuzzy_search_stops("zabink")
    assert hits and hits[0].stop.stop_id == "S2"


def test_get_next_departures(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    departures = schedule.get_next_departures(
        "S1", after_secs=5 * 3600, day=date(2026, 6, 15), limit=2
    )
    assert [entry["departure_time"] for entry in departures] == ["05:38:00", "25:30:00"]
    assert departures[0]["route_id"] == "R1"
    assert departures[1]["departure_datetime"] == "2026-06-16T01:30:00"


@pytest.mark.parametrize("pickup_type", ["0", "2", "3"])
def test_no_boarding_calls_do_not_consume_departure_limit(sample_gtfs, pickup_type):
    first, later = [row for row in sample_gtfs["stop_times"] if row["stop_id"] == "S1"]
    first["pickup_type"] = "1"
    later.update(pickup_type=pickup_type, drop_off_type="1")
    schedule = _loaded(sample_gtfs)

    departures = schedule.get_next_departures("S1", after_secs=0, day=date(2026, 6, 15), limit=1)
    assert [d["trip_id"] for d in departures] == ["T2"]


@pytest.mark.parametrize("route_type,mode", [("0", "tram"), ("3", "bus")])
def test_departure_transport_mode_uses_route_type(sample_gtfs, route_type, mode):
    sample_gtfs["routes"][0]["route_type"] = route_type
    schedule = _loaded(sample_gtfs)

    departures = schedule.get_next_departures("S2", after_secs=0, day=date(2026, 6, 15))

    assert [(d["route_id"], d["transport_mode"]) for d in departures] == [
        ("R1", mode),
        ("R2", "bus"),
        ("R1", mode),
    ]


def test_unsupported_route_type_does_not_affect_other_lines(sample_gtfs):
    sample_gtfs["routes"][0]["route_type"] = "99"
    schedule = _loaded(sample_gtfs)

    assert schedule.get_route("R1") is None
    assert [route.route_id for route in schedule.get_routes_for_stop("S2")] == ["R2"]
    departures = schedule.get_next_departures("S2", after_secs=0, day=date(2026, 6, 15))
    assert [(d["route_id"], d["transport_mode"]) for d in departures] == [("R2", "bus")]


def test_get_route_summary(sample_gtfs):
    schedule = _loaded(sample_gtfs)
    summary = schedule.get_route_summary("R1")
    assert summary["route_long_name"] == "Łęczyca"
    assert summary["directions"][0] == ["Rynek", "Żabinko"]


def test_real_feed_loads_into_object_model(real_gtfs):
    schedule = ZTMStaticSchedule.load(real_gtfs)
    assert len(schedule.get_all_stops()) == len(real_gtfs["stops"])
    assert len(schedule.get_all_routes()) == len(real_gtfs["routes"])

    expected_groups: dict[str, set[str]] = {}
    for row in real_gtfs["stops"]:
        expected_groups.setdefault(row["stop_name"].strip(), set()).add(row["stop_id"].strip())
    assert {
        group.stop_name: set(group.stop_ids) for group in schedule.get_all_stop_groups()
    } == expected_groups


def test_connection_templates_are_deduplicated_across_identical_service_days(sample_gtfs):
    sample_gtfs["calendar_dates"] = [
        {"service_id": "WKD", "date": "20260603", "exception_type": "2"},
    ]
    schedule = _loaded(sample_gtfs)
    by_day = schedule.data.connections_by_service_day

    # Mon Jun 1 and Tue Jun 2 have identical active services -> same tuple instance
    assert by_day[date(2026, 6, 1)] is by_day[date(2026, 6, 2)]
    # Wed Jun 3 has WKD removed -> not present
    assert date(2026, 6, 3) not in by_day
    # Sat Jun 6 has no active services -> not present
    assert date(2026, 6, 6) not in by_day
