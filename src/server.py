from __future__ import annotations

from functools import partial

from fastmcp import FastMCP
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware

from cli import StartupOptions
from ini import ini
from logging_config import logger
from mcp_server.lifespans import ztm_service_lifespan
from mcp_server.resources import mcp_resources
from mcp_server.tools import mcp_tools

SERVER_INSTRUCTIONS = """
This MCP server provides information about public transport in Poznań,
Poland, operated by ZTM Poznań.

Tool usage:
- These tools cover the ZTM Poznań network only: Poznań and the nearby towns and
  villages it serves. Do not use them when the user explicitly asks about another
  city, and do not present their results as data for another city.
- A stop name alone is not a question about another city, even if it contains the
  name of one: always look it up with search_stops. Do the same when you are not
  sure whether a nearby place is served.
- Search supplied stop names or places with search_stops before asking for a more
  exact name. Do not require official stop names or platform numbers.
- If the given name is an obvious misspelling of one stop, assume that stop and use
  its correct name in the answer. If it is a different word or could mean several
  stops, do not pick one: ask the user which stop they mean.
- Use search_routes to verify route numbers and find matching routes.
- Use the appropriate tool when answering factual questions about stops
  or routes. Do not rely on model memory for this information.
- Use the tool arguments to search for the stop name or route number
  provided by the user.
- Treat tool results as the source of truth. Do not invent results or
  claim that a stop or route exists when the tools do not confirm it.
- When there are multiple stops with the same name, always consider
  routes from all of them.
- Ask only for missing required information, never for a choice of stop IDs
  or codes. Clarify genuinely different places by name.
- If a tool results contain delay, always inform the user about it.

Limitations:
- Do not infer departure times from stop or route search results.
"""


def create_server(options: StartupOptions | None = None) -> FastMCP:
    """Create a configured server without starting its lifespan or transport."""

    logger.info("Creating MCP server")
    options = options or StartupOptions()

    mcp = FastMCP(
        "ztm-poznan",
        instructions=SERVER_INSTRUCTIONS,
        strict_input_validation=True,
        mask_error_details=True,
        lifespan=partial(ztm_service_lifespan, options=options),
    )

    logger.debug("Mounting MCP tools")
    mcp.mount(mcp_tools)

    logger.debug("Mounting MCP resources")
    mcp.mount(mcp_resources)

    logger.info("MCP server created")
    return mcp


def run_server(mcp: FastMCP) -> None:
    """Run a configured server using the application's HTTP settings."""
    logger.info(
        "Starting MCP HTTP server on %s:%s (stateless HTTP)", ini.server_host, ini.server_port
    )
    mcp.run(
        transport="http",
        host=ini.server_host,
        port=ini.server_port,
        stateless_http=True,
        middleware=[
            Middleware(
                CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
            )
        ],
    )
    logger.info("MCP HTTP server stopped")
