"""FastMCP-style server (`MCPServer` in mcp 2.x). Tools are registered in `create_server`."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from deskapi_mcp.client import DeskAPIClient
from deskapi_mcp.config import Settings
from deskapi_mcp.tools import orders, reports, reservations
from deskapi_mcp.tools._common import make_call, read_only
from deskapi_mcp.untrusted import FENCE_NOTE

INSTRUCTIONS = (
    "Tools for support staff to look up DeskAPI orders through its REST API. "
    "whoami: the acting user and role. search_orders: find orders (paged). get_order: one "
    "order with payments, refunds and history. explain_price: how a total was computed. "
    "list_reservations: stock reservations. get_sales_report: sales totals (analyst/manager). "
    f"{FENCE_NOTE} Ask the user before any action that changes data."
)


def create_server(settings: Settings, *, client: DeskAPIClient | None = None) -> MCPServer:
    """Build the server. `client` is injectable for tests; otherwise one is created and closed
    with the server's lifespan."""
    holder: dict[str, DeskAPIClient] = {}
    if client is not None:
        holder["client"] = client

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        owns = "client" not in holder
        if owns:
            holder["client"] = DeskAPIClient(settings)
        try:
            yield
        finally:
            if owns:
                await holder.pop("client").aclose()

    mcp = MCPServer("deskapi", instructions=INSTRUCTIONS, lifespan=lifespan, log_level=None)

    call = make_call(lambda: holder["client"])

    @mcp.tool(title="Who am I", annotations=read_only("Who am I"))
    async def whoami() -> dict[str, Any]:
        """Return the DeskAPI user this server acts as (id, email, full name, role)."""
        me = await call("GET", "/api/v1/me")
        if not isinstance(me, dict):
            raise ToolError("DeskAPI returned an unexpected response for /me. Tell the operator.")
        return {k: me.get(k) for k in ("id", "email", "full_name", "role")}

    for module in (orders, reservations, reports):
        module.register(mcp, call)
    return mcp
