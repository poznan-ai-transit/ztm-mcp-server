"""Tests for the MCP tool and resource callables.

FastMCP's ``@mcp.tool()`` / ``@mcp.resource()`` register the function as a side
effect but return the original callable, so they can be invoked directly.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from mcp_server.resources import list_routes_and_stops
from mcp_server.tools import (
    get_departures,
    get_routes_for_stop,
    search_connection,
    search_routes,
    search_stops,
)
from server import create_server
from services.ztm_schedule_repository import WARSAW, ScheduleEntry, ScheduleRepository
from services.ztm_service import ZTMService
from services.ztm_static_schedule import ZTMStaticSchedule


def _group_id(schedule, platform_id):
    return next(
        group.group_id for group in schedule.get_all_stop_groups() if platform_id in group.stop_ids
    )


def test_search_stops_uses_schedule_wrapper(sample_gtfs):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    results = search_stops("zabink", date="2026-06-15", ctx=_ctx_for_schedule(schedule))
    assert results
    assert results[0]["group_id"] == _group_id(schedule, "S2")
    assert results[0]["stop_name"] == "Żabinko"


def test_stop_search_limit_counts_names_with_many_platforms(sample_gtfs):
    platform = sample_gtfs["stops"][0]
    sample_gtfs["stops"].extend({**platform, "stop_id": f"extra-{i}"} for i in range(10))
    sample_gtfs["stops"].append({**platform, "stop_id": "nearby", "stop_name": "Rynek Dworzec"})
    schedule = ZTMStaticSchedule.load(sample_gtfs)

    results = search_stops("Rynek", limit=2, date="2026-06-15", ctx=_ctx_for_schedule(schedule))
    assert [row["stop_name"] for row in results] == ["Rynek", "Rynek Dworzec"]
    assert results[0]["group_id"] == _group_id(schedule, "S1")


def test_search_routes_uses_schedule_wrapper(sample_gtfs):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    results = search_routes("Łęczyca", date="2026-06-15", ctx=_ctx_for_schedule(schedule))
    assert results
    assert results[0]["route_id"] == "R1"
    assert results[0]["route_long_name"] == "Łęczyca"
    assert "directions" in results[0]


@pytest.mark.parametrize("search", [search_stops, search_routes])
@pytest.mark.parametrize("query", ["", " ", "\t\n"])
def test_search_rejects_blank_queries(search, query):
    with pytest.raises(ToolError, match="Invalid query"):
        search(query, ctx=_ctx_with(ScheduleRepository()))


@pytest.mark.parametrize("search", [search_stops, search_routes])
@pytest.mark.parametrize("limit", [-1, 0, 101, True, 1.5])
def test_search_rejects_invalid_limits(search, limit):
    with pytest.raises(ToolError, match="Invalid limit. Use an integer from 1 to 100."):
        search("Rynek", limit=limit, ctx=_ctx_with(ScheduleRepository()))


@pytest.mark.parametrize("search,query", [(search_stops, "Rynek"), (search_routes, "R1")])
@pytest.mark.parametrize("limit", [1, 100])
def test_search_accepts_limit_boundaries(sample_gtfs, search, query, limit):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    result = search(query, limit=limit, date="2026-06-15", ctx=_ctx_for_schedule(schedule))
    assert 1 <= len(result) <= limit
    assert (
        search(
            "zzzzzzzzzzzzzzzzzzzzzz",
            limit=limit,
            date="2026-06-15",
            ctx=_ctx_for_schedule(schedule),
        )
        == []
    )


def test_stop_group_combines_platform_routes_and_departures(sample_gtfs):
    sample_gtfs["feed_info"][0]["feed_end_date"] = "20260614"
    earlier_schedule = ZTMStaticSchedule.load(sample_gtfs)
    sample_gtfs["feed_info"][0]["feed_start_date"] = "20260615"
    sample_gtfs["feed_info"][0]["feed_end_date"] = "20260630"
    sample_gtfs["stops"][1]["stop_name"] = "Rynek"
    sample_gtfs["routes"][0]["route_type"] = "0"
    overnight = next(row for row in sample_gtfs["stop_times"] if row["trip_id"] == "T2")
    overnight["stop_id"] = "S2"
    second = sample_gtfs["stop_times"][1]
    sample_gtfs["stop_times"].append({**second, "stop_id": "S1"})
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    repository = ScheduleRepository(
        [
            ScheduleEntry("first.zip", datetime(2026, 6, 1, tzinfo=WARSAW), earlier_schedule),
            ScheduleEntry("second.zip", datetime(2026, 6, 15, tzinfo=WARSAW), schedule),
        ]
    )
    ctx = _ctx_with(repository)
    day = "2026-06-15"

    (match,) = search_stops("Rynek", limit=1, date=day, ctx=ctx)
    group_id = match["group_id"]
    routes = get_routes_for_stop(group_id, date=day, ctx=ctx)
    assert [route["route_id"] for route in routes] == ["R1", "R2"]

    assert search_stops("zabinko", date="2026-06-12", ctx=ctx)[0]["stop_name"] != "Rynek"
    earlier = get_departures(group_id, "R1", "2026-06-12", "05:00", ctx=ctx)
    assert [row["departure_time"] for row in earlier["departures"]] == ["05:38:00", "25:30:00"]

    # Each trip stops at both platforms in a row, so only its last departure is listed.
    result = get_departures(group_id, "R1", day, "05:00", limit=2, ctx=ctx)
    assert result["group_id"] == group_id
    assert [row["departure_time"] for row in result["departures"]] == ["05:43:00", "25:35:00"]
    assert [row["transport_mode"] for row in result["departures"]] == ["tram"] * 2

    bus = get_departures(group_id, "R2", day, "05:00", ctx=ctx)
    assert [row["transport_mode"] for row in bus["departures"]] == ["bus"]


def test_departures_keep_later_return_to_the_same_stop_group(sample_gtfs):
    sample_gtfs["stops"][2]["stop_name"] = "Rynek"
    first = sample_gtfs["stop_times"][0]
    sample_gtfs["stop_times"].append(
        {
            **first,
            "stop_id": "S3",
            "arrival_time": "06:20:00",
            "departure_time": "06:20:00",
            "stop_sequence": "2",
        }
    )
    schedule = ZTMStaticSchedule.load(sample_gtfs)

    result = get_departures(
        _group_id(schedule, "S1"),
        "R1",
        "2026-06-15",
        "05:00",
        limit=2,
        ctx=_ctx_for_schedule(schedule),
    )
    assert [(d["trip_id"], d["departure_time"]) for d in result["departures"]] == [
        ("T1", "05:38:00"),
        ("T1", "06:20:00"),
    ]


def test_alighting_only_platform_is_not_listed_for_departures(sample_gtfs):
    sample_gtfs["stops"][1]["stop_name"] = "Rynek"
    for row in sample_gtfs["stop_times"]:
        if row["stop_id"] == "S2":
            row["pickup_type"] = "1"
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    ctx = _ctx_for_schedule(schedule)
    day = "2026-06-15"

    result = get_departures(_group_id(schedule, "S1"), "R1", day, "05:00", limit=2, ctx=ctx)
    assert [(d["trip_id"], d["stop_sequence"]) for d in result["departures"]] == [
        ("T1", 0),
        ("T2", 0),
    ]


def test_alighting_only_platform_can_be_a_connection_destination(sample_gtfs):
    for row in sample_gtfs["stop_times"]:
        if row["stop_id"] == "S2":
            row["pickup_type"] = "1"
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    journeys = search_connection(
        _group_id(schedule, "S1"),
        _group_id(schedule, "S2"),
        "2026-06-15",
        "05:00",
        max_transfers=0,
        ctx=_ctx_for_schedule(schedule),
    )
    leg = journeys[0]["legs"][0]
    assert leg["trip_id"] == "T1"
    assert leg["to_stop_id"] == "S2"
    assert leg["arrival_time"] == "2026-06-15T05:43:00"


def test_departures_filter_line_before_limit(sample_gtfs):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    result = get_departures(
        _group_id(schedule, "S2"),
        "R2",
        "2026-06-15",
        "05:00",
        limit=1,
        ctx=_ctx_for_schedule(schedule),
    )
    assert result["stop_name"] == "Żabinko"
    assert result["route_short_name"] == "2"
    assert result["realtime"] is False
    assert [d["departure_time"] for d in result["departures"]] == ["06:10:00"]
    assert result["departures"][0]["trip_headsign"] == "Dworzec"


def test_departures_filter_direction_before_limit(sample_gtfs):
    sample_gtfs["trips"][1]["direction_id"] = "1"
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    result = get_departures(
        _group_id(schedule, "S1"),
        "R1",
        "2026-06-15",
        "05:00",
        direction_id=1,
        limit=1,
        ctx=_ctx_for_schedule(schedule),
    )
    assert [d["trip_id"] for d in result["departures"]] == ["T2"]
    assert result["departures"][0]["departure_datetime"] == "2026-06-16T01:30:00"


@pytest.mark.parametrize(
    "stop,route,day,time,direction",
    [
        ("S3", "R1", "2026-06-15", "05:00", None),
        ("S2", "R2", "2026-06-15", "06:11", None),
        ("S2", "R2", "2026-06-14", "05:00", None),
        ("S2", "R2", "2026-06-15", "05:00", 0),
    ],
)
def test_departures_no_matching_service(sample_gtfs, stop, route, day, time, direction):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    assert (
        get_departures(
            _group_id(schedule, stop), route, day, time, direction, ctx=_ctx_for_schedule(schedule)
        )["departures"]
        == []
    )


@pytest.mark.parametrize("day", ["2026-05-31", "2026-07-01"])
def test_departures_reject_dates_outside_dataset(sample_gtfs, day):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    with pytest.raises(
        ToolError, match=r"Supported date ranges \(inclusive\): 2026-06-01 to 2026-06-30"
    ) as exc:
        get_departures(
            _group_id(schedule, "S1"), "R1", day, "05:00", ctx=_ctx_for_schedule(schedule)
        )
    assert day in str(exc.value)


@pytest.mark.parametrize(
    "day,departure_datetime",
    [
        ("2026-06-01", "2026-06-02T01:30:00"),
        ("2026-06-30", "2026-07-01T01:30:00"),
    ],
)
def test_departures_accept_feed_boundaries_and_overnight_trips(
    sample_gtfs, day, departure_datetime
):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    result = get_departures(
        _group_id(schedule, "S1"), "R1", day, "23:00", ctx=_ctx_for_schedule(schedule)
    )
    assert result["departures"][0]["departure_datetime"] == departure_datetime


def test_departures_calendar_exceptions_and_inclusive_time(sample_gtfs):
    sample_gtfs["calendar_dates"] = [
        {"service_id": "WKD", "date": "20260614", "exception_type": "1"},
        {"service_id": "WKD", "date": "20260615", "exception_type": "2"},
    ]
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    result = get_departures(
        _group_id(schedule, "S2"), "R2", "2026-06-14", "06:10", ctx=_ctx_for_schedule(schedule)
    )
    assert result == get_departures(
        _group_id(schedule, "S2"), "R2", "2026-06-14", "06:10", ctx=_ctx_for_schedule(schedule)
    )
    assert result["departures"][0]["departure_time"] == "06:10:00"
    assert (
        get_departures(
            _group_id(schedule, "S2"), "R2", "2026-06-15", "06:10", ctx=_ctx_for_schedule(schedule)
        )["departures"]
        == []
    )


@pytest.mark.parametrize(
    "override",
    [
        {"date": "2026-02-30"},
        {"date": "20260615"},
        {"time": "24:00"},
        {"time": "06:60"},
        {"time": "6:10"},
        {"limit": 0},
        {"limit": -1},
        {"limit": 101},
        {"limit": True},
        {"limit": 1.5},
        {"direction_id": 2},
        {"group_id": "missing"},
        {"route_id": "missing"},
    ],
)
def test_departures_invalid_input(sample_gtfs, override):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    arguments = {
        "group_id": _group_id(schedule, "S2"),
        "route_id": "R2",
        "date": "2026-06-15",
        "time": "06:10",
    }
    with pytest.raises(ToolError):
        get_departures(**(arguments | override), ctx=_ctx_for_schedule(schedule))


def test_routes_for_stop_are_sorted_and_serializable(sample_gtfs):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    result = get_routes_for_stop(
        _group_id(schedule, "S2"), date="2026-06-15", ctx=_ctx_for_schedule(schedule)
    )
    assert [r["route_id"] for r in result] == ["R1", "R2"]
    assert result[0]["route_short_name"] == "1"
    assert result == get_routes_for_stop(
        _group_id(schedule, "S2"), date="2026-06-15", ctx=_ctx_for_schedule(schedule)
    )
    with pytest.raises(ToolError, match="search_stops"):
        get_routes_for_stop("missing", date="2026-06-15", ctx=_ctx_for_schedule(schedule))


def _resolve_schema(root: dict, node: dict) -> dict:
    """Follow local JSON references while also accepting inline schemas."""
    seen = set()
    while "$ref" in node:
        ref = node["$ref"]
        assert ref.startswith("#/") and ref not in seen, ref
        seen.add(ref)
        node = root
        for part in ref[2:].split("/"):
            node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def test_new_tools_through_mcp(sample_gtfs, monkeypatch):
    sample_gtfs["routes"][0]["route_type"] = "0"
    schedule = ZTMStaticSchedule.load(sample_gtfs)

    initialize = ZTMService.initialize

    def initialize_with_repository(**kwargs):
        initialize(**kwargs)
        ZTMService.instance().repository = _repository_with(schedule)

    monkeypatch.setattr(ZTMService, "initialize", initialize_with_repository)
    monkeypatch.setattr(ZTMService, "start_daily_refresh", lambda self: None)
    monkeypatch.setattr(ZTMService, "stop_daily_refresh", lambda self: None)

    async def check():
        async with Client(create_server()) as client:
            # Requests must use the repository captured by the lifespan.
            ZTMService.instance().repository = ScheduleRepository()
            tools = await client.list_tools()
            assert all("ctx" not in tool.inputSchema["properties"] for tool in tools)
            by_name = {tool.name: tool for tool in tools}
            for name in ("get_routes_for_stop", "get_departures"):
                group_id_schema = by_name[name].inputSchema["properties"]["group_id"]
                assert group_id_schema["type"] == "string"
                assert "group_id" in by_name[name].inputSchema["required"]
                assert "search_stops" in group_id_schema["description"]
            for name, fields in (
                ("search_stops", {"group_id", "stop_name", "score"}),
                ("search_routes", {"route_id", "directions", "score", "transport_mode"}),
                ("get_routes_for_stop", {"route_id", "agency_id", "transport_mode"}),
            ):
                schema = by_name[name].outputSchema
                assert schema is not None
                result = _resolve_schema(schema, schema)
                # FastMCP wraps list outputs in a result property for MCP's
                # object output schema; model fields may be inline or referenced.
                if result.get("type") == "object":
                    assert "result" in result["required"]
                    result = _resolve_schema(schema, result["properties"]["result"])
                assert result["type"] == "array"
                item = _resolve_schema(schema, result["items"])
                assert fields <= item["properties"].keys()
                assert fields <= set(item["required"])
                if "transport_mode" in fields:
                    assert "route_type" not in item["properties"]
                    assert set(item["properties"]["transport_mode"]["enum"]) == {"tram", "bus"}
            schema = by_name["get_departures"].outputSchema
            assert schema is not None
            response = _resolve_schema(schema, schema)
            departures_schema = _resolve_schema(schema, response["properties"]["departures"])
            assert departures_schema["type"] == "array"
            departure = _resolve_schema(schema, departures_schema["items"])
            assert "transport_mode" in departure["required"]
            assert "route_type" not in departure["properties"]
            assert set(departure["properties"]["transport_mode"]["enum"]) == {"tram", "bus"}
            assert {"departure_time", "departure_datetime", "stop_sequence"} <= (
                departure["properties"].keys()
            )
            names = {tool.name for tool in tools}
            stops = await client.call_tool("search_stops", {"query": "Rynek", "date": "2026-06-15"})
            assert stops.structured_content["result"][0]["group_id"] == _group_id(schedule, "S1")
            stops = await client.call_tool(
                "search_stops", {"query": "zabinko", "date": "2026-06-15"}
            )
            (match,) = stops.structured_content["result"]
            assert set(match) == {"group_id", "stop_name", "score"}
            group_id = match["group_id"]
            found_routes = await client.call_tool(
                "search_routes", {"query": "R1", "date": "2026-06-15"}
            )
            assert found_routes.structured_content["result"][0]["route_id"] == "R1"
            assert found_routes.structured_content["result"][0]["transport_mode"] == "tram"
            assert {"get_departures", "get_routes_for_stop"} <= names
            departure_arguments = {
                "group_id": group_id,
                "route_id": "R2",
                "date": "2026-06-15",
                "time": "06:10",
            }
            departures = await client.call_tool("get_departures", departure_arguments)
            assert departures.structured_content["departures"][0]["departure_time"] == "06:10:00"
            assert departures.structured_content["departures"][0]["transport_mode"] == "bus"
            with pytest.raises(
                ToolError, match=r"Supported date ranges \(inclusive\): 2026-06-01 to 2026-06-30"
            ):
                await client.call_tool(
                    "get_departures", departure_arguments | {"date": "2026-07-01"}
                )
            routes = await client.call_tool(
                "get_routes_for_stop", {"group_id": group_id, "date": "2026-06-15"}
            )
            assert [r["route_id"] for r in routes.structured_content["result"]] == ["R1", "R2"]
            assert [r["transport_mode"] for r in routes.structured_content["result"]] == [
                "tram",
                "bus",
            ]
            journeys = await client.call_tool(
                "search_connection",
                {
                    "from_group_id": _group_id(schedule, "S1"),
                    "to_group_id": _group_id(schedule, "S3"),
                    "date": "2026-06-15",
                    "time": "05:30",
                },
            )
            legs = journeys.structured_content["result"][0]["legs"]
            assert [leg["transport_mode"] for leg in legs] == ["tram", "bus"]
            assert all("route_type" not in leg for leg in legs)

    asyncio.run(check())


# --------------------------------------------------------------------------- #
# list_routes_and_stops resource
# --------------------------------------------------------------------------- #


def _ctx_with(repository: ScheduleRepository) -> SimpleNamespace:
    """Minimal stand-in for a fastmcp Context exposing the lifespan storage."""
    return SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context={"ztm_static_storage": repository})
    )


def test_list_routes_and_stops_empty_storage():
    with pytest.raises(ValueError, match="No GTFS schedule covers"):
        list_routes_and_stops("2026-06-15", _ctx_with(ScheduleRepository()))


def _repository_with(schedule):
    return ScheduleRepository(
        [ScheduleEntry("test.zip", datetime(2026, 6, 1, tzinfo=WARSAW), schedule)]
    )


def _ctx_for_schedule(schedule):
    return _ctx_with(_repository_with(schedule))


def test_list_routes_and_stops_reflects_storage(sample_gtfs):
    sample_gtfs["routes"][0]["route_type"] = "0"
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    out = list_routes_and_stops("2026-06-15", _ctx_for_schedule(schedule))
    assert {r["route_id"]: r["transport_mode"] for r in out["routes"]} == {
        "R1": "tram",
        "R2": "bus",
    }
    assert all("route_type" not in r for r in out["routes"])
    assert {s["stop_id"] for s in out["stops"]} == {"S1", "S2", "S3"}


def test_list_routes_and_stops_returns_plain_json_types(sample_gtfs):
    schedule = ZTMStaticSchedule.load(sample_gtfs)
    out = list_routes_and_stops("2026-06-15", _ctx_for_schedule(schedule))
    assert type(out["routes"]) is list
    assert type(out["routes"][0]) is dict
    assert type(out["stops"]) is list
    assert type(out["stops"][0]) is dict


# --------------------------------------------------------------------------- #
# Integration: real service output flowing through storage into the resource
# --------------------------------------------------------------------------- #


@pytest.mark.slow
def test_service_to_storage_to_resource_pipeline(real_gtfs):
    """Mirror the production path: ZTMService loads -> storage holds -> resource reads."""
    schedule = ZTMStaticSchedule.load(real_gtfs)

    out = list_routes_and_stops(
        schedule.available_date_range[0].isoformat(), _ctx_for_schedule(schedule)
    )
    assert len(out["routes"]) == len(real_gtfs["routes"])
    assert len(out["stops"]) == len(real_gtfs["stops"])
    # Diacritics survive the full round trip.
    names = "".join(s.get("stop_name", "") for s in out["stops"])
    assert any(ch in names for ch in "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")
