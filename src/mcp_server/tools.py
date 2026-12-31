# tools.py
from __future__ import annotations

import re
from dataclasses import asdict
from datetime import date as calendar_date
from datetime import datetime
from operator import itemgetter
from typing import Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError

from logging_config import logger
from mcp_server.schemas import (
    DeparturesResponse,
    Route,
    RouteSearchResult,
    ScheduledDeparture,
    StopGroupId,
    StopGroupMatch,
)
from services.ztm_connection_search import (
    ConnectionSearchRequest,
    ZTMConnectionSearchService,
)
from services.ztm_realtime_delays import ZTMRealtimeDelays
from services.ztm_schedule_repository import ScheduleRepository, warsaw_today
from services.ztm_service_alerts import GTFSAlertsError, ZTMServiceAlerts
from services.ztm_static_schedule import ZTMStaticSchedule
from services.ztm_vehicle_catalog import ZTMVehicleCatalog

mcp_tools: FastMCP = FastMCP("ztm-poznan-tools")


def _validate_limit(limit: int) -> None:
    """Apply the same result limit to all tools returning bounded lists."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ToolError("Invalid limit. Use an integer from 1 to 100.")


def _validate_search(query: str, limit: int) -> None:
    if not query.strip():
        raise ToolError("Invalid query. Provide a non-empty stop or route name/number.")
    _validate_limit(limit)


def _parse_service_date(value: str | None) -> calendar_date:
    if value is None:
        return warsaw_today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ToolError("Invalid date. Use YYYY-MM-DD.")
    try:
        return calendar_date.fromisoformat(value)
    except ValueError as exc:
        raise ToolError("Invalid date. Provide a valid calendar date as YYYY-MM-DD.") from exc


def _get_schedule(ctx: Context, day: calendar_date) -> ZTMStaticSchedule:
    """Pin one date-selected feed for the whole tool call."""
    request_context = ctx.request_context
    if request_context is None:
        raise RuntimeError("Tool requires an active MCP request context")
    repository: ScheduleRepository = request_context.lifespan_context["ztm_static_storage"]
    try:
        return repository.for_date(day)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _get_vehicle_catalog(ctx: Context) -> ZTMVehicleCatalog | None:
    request_context = ctx.request_context
    if request_context is None:
        return None
    return request_context.lifespan_context.get("ztm_vehicle_catalog")


def _get_alerts_service(ctx: Context) -> ZTMServiceAlerts:
    request_context = ctx.request_context
    if request_context is None:
        raise RuntimeError("Tool requires an active MCP request context")
    service: ZTMServiceAlerts | None = request_context.lifespan_context.get("ztm_service_alerts")
    if service is None:
        raise ToolError("Service alerts feed is not available.")
    return service


@mcp_tools.tool()
def search_stops(
    query: str, limit: int = 10, *, date: str | None = None, ctx: Context
) -> list[StopGroupMatch]:
    """
    Search transit stops by name.

    Optional date (YYYY-MM-DD) selects a feed, defaulting to today in Europe/Warsaw.
    For a departure or journey query, resolve IDs using that same service date.

    Before calling, obtain a stop name or place from the conversation. If missing, ask
    which stop and wait for the answer. Do not guess a name or use an empty query.
    Prefer exact name matches; keep different-name alternatives separate.
    Results are similar names, not only exact matches. If the stop you use is spelled
    differently than the user wrote it, say so in the answer.
    Pass the group's group_id unchanged to get_routes_for_stop or get_departures.
    Blank queries are rejected. Limit caps the number of names and must be from 1 to 100.
    No matching stops returns an empty list, not an error.

    Examples:
    - Poznań Główny
    - Rondo Kaponiera
    - os. Sobieskiego
    """
    logger.debug("search_stops: query=%r limit=%d", query, limit)
    _validate_search(query, limit)
    schedule = _get_schedule(ctx, _parse_service_date(date))
    groups_by_name = {group.stop_name: group for group in schedule.get_all_stop_groups()}
    matches = schedule.fuzzy_search_stops(query, limit=len(schedule.data.stops_by_id))
    matched_stops: list[StopGroupMatch] = []
    seen_names: set[str] = set()
    for match in matches:
        name = match.stop.stop_name
        if name in seen_names:
            continue
        seen_names.add(name)
        matched_stops.append(
            {"group_id": groups_by_name[name].group_id, "stop_name": name, "score": match.score}
        )
        if len(matched_stops) == limit:
            break
    logger.debug("search_stops returned %d stops", len(matched_stops))
    return matched_stops


@mcp_tools.tool()
def search_routes(
    query: str, limit: int = 10, *, date: str | None = None, ctx: Context
) -> list[RouteSearchResult]:
    """
    Search routes by number or name.

    Optional date (YYYY-MM-DD) selects a feed, defaulting to today in Europe/Warsaw.
    For a departure query, resolve IDs using that same service date.

    Before calling, obtain a line number or route name from the conversation.
    If missing, ask which line and wait for the answer. Do not guess or use an
    empty query. If matches are ambiguous, ask before selecting a route_id.
    Blank queries are rejected. Limit must be an integer from 1 to 100.
    No matching routes returns an empty list, not an error.

    Examples:
    - 904
    - 221
    - SYPNIEWO - GARBARY PKM
    """
    logger.debug("search_routes: query=%r limit=%d", query, limit)
    _validate_search(query, limit)
    schedule = _get_schedule(ctx, _parse_service_date(date))
    routes = schedule.search_routes(query, limit)
    logger.debug("search_routes returned %d routes", len(routes))
    return routes


@mcp_tools.tool()
def get_routes_for_stop(
    group_id: StopGroupId, *, date: str | None = None, ctx: Context
) -> list[Route]:
    """List unique static routes serving all platforms in a stop group.

    Resolve group_id with search_stops using the same date (YYYY-MM-DD).
    The date defaults to today in Europe/Warsaw. Routes are listed from
    the selected feed regardless of their operating date within that feed.
    If the stop is missing from the conversation, ask which stop and wait for
    the answer. Reuse an applicable group_id from search_stops.
    """
    logger.debug("get_routes_for_stop: group_id=%r", group_id)
    schedule = _get_schedule(ctx, _parse_service_date(date))
    group = schedule.get_stop_group(group_id)
    if group is None:
        raise ToolError("Unknown group_id. Use search_stops to find a valid stop group.")
    routes = {
        route.route_id: route
        for stop_id in group.stop_ids
        for route in schedule.get_routes_for_stop(stop_id)
    }
    logger.debug("get_routes_for_stop returned %d routes", len(routes))
    return [asdict(routes[route_id]) for route_id in sorted(routes)]


def _enrich_departure_with_realtime(
    departure: ScheduledDeparture,
    realtime_service: ZTMRealtimeDelays | None,
    service_day: calendar_date,
    vehicle_catalog: ZTMVehicleCatalog | None = None,
) -> ScheduledDeparture:
    """Enrich one scheduled departure without changing its scheduled fields."""

    result: ScheduledDeparture = {
        **departure,
        "realtime": False,
        "departure_delay_seconds": None,
        "realtime_departure_datetime": None,
        "realtime_status": None,
        "cancelled": False,
        "vehicle_id": None,
        "accessibility": None,
    }

    if realtime_service is None:
        return result

    vehicle_id = realtime_service.get_vehicle_id(departure["trip_id"], service_day)
    if vehicle_id:
        result["vehicle_id"] = vehicle_id
        if vehicle_catalog is not None:
            meta = vehicle_catalog.get(vehicle_id)
            if meta is not None:
                result["accessibility"] = meta.to_dict()

    trip_update = realtime_service.get_trip_updates(
        departure["trip_id"],
        service_day,
    )

    logger.info(
        "RT lookup trip_id=%r day=%s -> vehicle_id=%r (total active vehicles=%d)",
        departure["trip_id"],
        service_day,
        vehicle_id,
        len(realtime_service.snapshot.vehicles_by_trip) if realtime_service.snapshot else 0,
    )

    if trip_update is None:
        return result

    result["realtime"] = True

    if trip_update.trip_schedule_relationship == "CANCELED":
        result["cancelled"] = True
        result["realtime_status"] = "CANCELED"
        return result

    stop_update = realtime_service.get_stop_update(
        departure["trip_id"],
        departure["stop_sequence"],
        service_day,
    )

    if stop_update is None:
        return result

    result["realtime_status"] = stop_update.schedule_relationship

    if stop_update.schedule_relationship == "SKIPPED":
        return result

    result["departure_delay_seconds"] = stop_update.departure_delay

    if stop_update.predicted_departure is not None:
        result["realtime_departure_datetime"] = stop_update.predicted_departure.isoformat()

    return result


@mcp_tools.tool()
def get_departures(
    group_id: StopGroupId,
    route_id: str,
    date: str,
    time: str,
    direction_id: int | None = None,
    limit: int = 5,
    *,
    ctx: Context,
) -> DeparturesResponse:
    """Return scheduled departures for a line and stop from static GTFS.

    Before calling, obtain the stop, line, service date, and time from the
    conversation. Ask one concise question for missing details and wait for
    the answer. Reuse provided details and previously resolved IDs; never
    guess them. Results cover all platforms in the group.
    Direction and limit are optional and do not require clarification.

    Resolve group_id and route_id using search_stops and search_routes with this
    same date. Pass the IDs unchanged. Date is the GTFS service
    day (YYYY-MM-DD), and time is HH:MM (00:00 through 23:59), inclusive.
    Overnight departures may exceed 24:00 and belong to that service day;
    departure_datetime shows their actual calendar date. This does not search
    previous or subsequent service days. Times use Europe/Warsaw local time;
    departure_datetime has no UTC offset and must not be interpreted as UTC.
    Limit caps the combined results and must be an integer from 1 to 100.
    Direction is optional (0 or 1).
    Dates outside the loaded schedules are rejected with the supported date ranges.
    An empty departures list means no matching departures in that service day.
    """
    logger.debug(
        "get_departures: group_id=%r route_id=%r date=%r time=%r direction_id=%r limit=%d",
        group_id,
        route_id,
        date,
        time,
        direction_id,
        limit,
    )
    day = _parse_service_date(date)
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
        raise ToolError("Invalid time. Use HH:MM from 00:00 through 23:59.")
    if direction_id is not None and direction_id not in (0, 1):
        raise ToolError("Invalid direction_id. Use 0 or 1, or omit it.")
    _validate_limit(limit)

    schedule = _get_schedule(ctx, day)

    group = schedule.get_stop_group(group_id)
    route = schedule.get_route(route_id)
    if group is None:
        raise ToolError("Unknown group_id. Use search_stops to find a valid stop group.")
    if route is None:
        raise ToolError("Unknown route_id. Use search_routes to find a valid line.")
    hour, minute = map(int, time.split(":"))
    platform_departures = [
        departure
        for stop_id in group.stop_ids
        for departure in schedule.get_next_departures(
            stop_id,
            hour * 3600 + minute * 60,
            day,
            # Include every candidate so duplicate records cannot consume the shared limit.
            limit=len(schedule.data.departures_by_stop.get(stop_id, ())),
            route_id=route_id,
            direction_id=direction_id,
        )
    ]
    all_visits = {(d["trip_id"], d["stop_sequence"]) for d in platform_departures}
    departures = []
    seen_visits: set[tuple[str, int]] = set()
    for departure in sorted(
        platform_departures, key=itemgetter("departure_datetime", "trip_id", "stop_sequence")
    ):
        visit = (departure["trip_id"], departure["stop_sequence"])
        if visit in seen_visits:
            continue
        # A vehicle can stop at several platforms of the group in a row; keep only the last one.
        if (departure["trip_id"], departure["stop_sequence"] + 1) in all_visits:
            continue
        seen_visits.add(visit)
        departures.append(departure)
        if len(departures) == limit:
            break

    # Retrieve the realtime service from the MCP lifespan context.
    request_context = ctx.request_context

    realtime_service: ZTMRealtimeDelays | None = None

    if request_context is not None:
        realtime_service = request_context.lifespan_context.get("ztm_realtime_delays")

    vehicle_catalog = _get_vehicle_catalog(ctx)

    # Enrich the scheduled departures.
    enriched_departures = [
        _enrich_departure_with_realtime(
            departure=departure,
            realtime_service=realtime_service,
            service_day=day,
            vehicle_catalog=vehicle_catalog,
        )
        for departure in departures
    ]

    has_realtime = any(departure["realtime"] for departure in enriched_departures)

    logger.debug(
        "get_departures returned %d departures; %d with realtime information",
        len(enriched_departures),
        sum(1 for departure in enriched_departures if departure["realtime"]),
    )

    return {
        "group_id": group.group_id,
        "stop_name": group.stop_name,
        "route_id": route.route_id,
        "route_short_name": route.route_short_name,
        "date": date,
        "time": time,
        "direction_id": direction_id,
        "realtime": has_realtime,
        "departures": enriched_departures,
    }


@mcp_tools.tool()
def search_connection(
    from_group_id: StopGroupId,
    to_group_id: StopGroupId,
    date: str,
    time: str,
    max_transfers: int = 2,
    limit: int = 5,
    *,
    ctx: Context,
) -> list[dict[str, Any]]:
    """
    Search for complete public transport journeys between two stop groups.

    Before calling, obtain both stops, the service date, and departure time
    from the conversation. Ask one concise question for missing details.
    Resolve from_group_id and to_group_id using search_stops with this same
    date and pass the IDs unchanged.

    Date is the GTFS service day (YYYY-MM-DD).
    Time is HH:MM (00:00 through 23:59), inclusive.

    max_transfers is the maximum number of changes between vehicles.
    limit is the maximum number of journeys to return.

    A connection represents a complete journey across all platforms in the
    origin and destination stop groups. Each leg represents one continuous
    ride on a scheduled GTFS trip and retains its exact platform stop_id.

    This searches static GTFS data only. It does not include live delays
    or walking transfers. An empty list means no matching journeys were found.
    The selected feed is used throughout; journeys cannot combine different feeds.
    """
    logger.debug(
        "search_connection: from_group_id=%r to_group_id=%r "
        "date=%r time=%r max_transfers=%d limit=%d",
        from_group_id,
        to_group_id,
        date,
        time,
        max_transfers,
        limit,
    )

    # Validate date.
    day = _parse_service_date(date)

    # Validate time.
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
        raise ToolError("Invalid time. Use HH:MM from 00:00 through 23:59.")

    # Validate search parameters.
    if not 0 <= max_transfers <= 10:
        raise ToolError("Invalid max_transfers. Use a number from 0 to 10.")

    if not 1 <= limit <= 100:
        raise ToolError("Invalid limit. Use a number from 1 to 100.")

    # Use the schedule initialized by the MCP server lifespan.
    schedule = _get_schedule(ctx, day)

    # Validate stop group IDs before searching.
    if schedule.get_stop_group(from_group_id) is None:
        raise ToolError("Unknown origin group_id. Use search_stops to find a valid stop group.")

    if schedule.get_stop_group(to_group_id) is None:
        raise ToolError(
            "Unknown destination group_id. Use search_stops to find a valid stop group."
        )

    departure_time = datetime.strptime(
        f"{day.isoformat()} {time}",
        "%Y-%m-%d %H:%M",
    )

    request_context = ctx.request_context
    realtime_service: ZTMRealtimeDelays | None = (
        request_context.lifespan_context.get("ztm_realtime_delays")
        if request_context is not None
        else None
    )

    service = ZTMConnectionSearchService(
        schedule=schedule,
        realtime_service=realtime_service,
    )

    connections = service.search_connections(
        ConnectionSearchRequest(
            from_group_id=from_group_id,
            to_group_id=to_group_id,
            departure_time=departure_time,
            max_transfers=max_transfers,
            limit=limit,
        )
    )

    logger.debug(
        "search_connection returned %d connections",
        len(connections),
    )

    def serialize(value: Any) -> Any:
        if isinstance(value, (datetime, calendar_date)):
            return value.isoformat()
        if isinstance(value, dict):
            return {key: serialize(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [serialize(item) for item in value]
        return value

    return [serialize(asdict(connection)) for connection in connections]


@mcp_tools.tool()
def get_service_alerts(
    route_id: str | None = None,
    stop_id: str | None = None,
    active_only: bool = True,
    limit: int = 20,
    *,
    ctx: Context,
) -> list[dict[str, Any]]:
    """Return ZTM Poznań service alerts (detours, disruptions, stop closures, notices).

    Optional filters:
    - route_id: filter alerts affecting a specific line (resolve via search_routes first).
    - stop_id: filter alerts by an exact GTFS platform ID from list_routes_and_stops.
      Preserve leading zeros.
    - active_only: when True (default), returns only alerts currently in effect in
      Europe/Warsaw; set to False to include scheduled upcoming or recently ended alerts.
    - limit: integer from 1 to 100 (default 20).

    When both route_id and stop_id are omitted, returns all active network-wide alerts.
    """
    logger.debug(
        "get_service_alerts: route_id=%r stop_id=%r active_only=%r limit=%d",
        route_id,
        stop_id,
        active_only,
        limit,
    )
    _validate_limit(limit)

    if route_id is not None and not route_id.strip():
        raise ToolError("Invalid route_id. Provide a non-empty route_id or omit it.")
    if stop_id is not None and not stop_id.strip():
        raise ToolError("Invalid stop_id. Provide a non-empty stop_id or omit it.")

    alerts_service = _get_alerts_service(ctx)
    try:
        alerts = alerts_service.get_alerts(
            route_id=route_id,
            stop_id=stop_id,
            active_only=active_only,
        )
    except GTFSAlertsError as exc:
        raise ToolError(str(exc)) from exc

    logger.debug("get_service_alerts returned %d alerts", len(alerts[:limit]))
    return [alert.to_dict() for alert in alerts[:limit]]
