"""Static GTFS response contracts exposed by the MCP tools.

TypedDict keeps responses as ordinary dictionaries while giving FastMCP concrete
JSON schemas. All fields are required; only explicitly nullable fields allow null.
"""

from typing import Annotated, Any, Literal

from pydantic import Field
from typing_extensions import TypedDict

from services.ztm_static_schedule import TransportMode

StopGroupId = Annotated[
    str,
    Field(description="Exact group_id returned by search_stops for the same service date."),
]


class StopGroupMatch(TypedDict):
    """One named stop group and its similarity score."""

    group_id: StopGroupId
    stop_name: str
    score: float


class Route(TypedDict):
    """Route metadata returned when listing routes serving a stop."""

    route_id: str
    agency_id: str
    route_short_name: str
    route_long_name: str
    transport_mode: TransportMode


class RouteSearchResult(TypedDict):
    """Route search result with ordered stop names for each direction.

    Direction keys become strings when serialized as JSON object keys.
    """

    route_id: str
    route_short_name: str
    route_long_name: str
    transport_mode: TransportMode
    directions: dict[int, list[str]]
    score: float


class ScheduledDeparture(TypedDict):
    """One scheduled departure; no live prediction or delay is included."""

    departure_time: Annotated[
        str, Field(description="GTFS service-day time HH:MM:SS; hours may exceed 23.")
    ]
    departure_datetime: Annotated[
        str,
        Field(
            description=(
                "ISO Europe/Warsaw local datetime on the actual calendar day, "
                "without a UTC offset; not UTC."
            )
        ),
    ]
    trip_id: str
    route_id: str
    route_short_name: str
    transport_mode: TransportMode
    trip_headsign: str
    direction_id: int
    stop_sequence: int

    realtime: bool
    departure_delay_seconds: Annotated[
        int | None,
        Field(description="Live departure delay in seconds (negative = early, positive = late)."),
    ]
    realtime_departure_datetime: str | None
    realtime_status: str | None
    cancelled: bool
    vehicle_id: str | None
    accessibility: dict[str, Any] | None


class DeparturesResponse(TypedDict):
    """Scheduled departures and the query context"""

    group_id: StopGroupId
    stop_name: str
    route_id: str
    route_short_name: str
    date: Annotated[str, Field(description="GTFS service date in YYYY-MM-DD format.")]
    time: Annotated[
        str,
        Field(description="Inclusive Europe/Warsaw start time, HH:MM from 00:00 through 23:59."),
    ]
    direction_id: Literal[0, 1] | None
    realtime: bool
    departures: list[ScheduledDeparture]
