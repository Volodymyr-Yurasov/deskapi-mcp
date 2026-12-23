"""`list_reservations`."""

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from deskapi_mcp import shaping

from ._common import DEFAULT_PAGE, MAX_ID, MAX_PAGE, Call, build, params, read_only, text_arg

ReservationStatus = Literal["active", "converted", "released", "expired"]


def register(server: MCPServer, call: Call) -> None:
    @server.tool(
        title="List reservations",
        annotations=read_only("List reservations"),
        description=(
            "Stock reservations (id, product_id, sku, qty, status, expires, created), "
            "optionally filtered by status or product. `next_cursor` is present when more "
            "pages exist."
        ),
    )
    async def list_reservations(
        status: Annotated[
            ReservationStatus | None,
            Field(
                description="Effective status; an active reservation past its expiry is `expired`."
            ),
        ] = None,
        product_id: Annotated[
            int | None, Field(ge=1, le=MAX_ID, description="Only this product's reservations.")
        ] = None,
        limit: Annotated[
            int, Field(ge=1, le=MAX_PAGE, description=f"Page size, 1..{MAX_PAGE}.")
        ] = DEFAULT_PAGE,
        cursor: Annotated[
            str | None, Field(description="`next_cursor` from the previous page.")
        ] = None,
    ) -> dict[str, Any]:
        cursor = text_arg("cursor", cursor)
        body = await call(
            "GET",
            "/api/v1/reservations",
            params=params(status=status, product_id=product_id, limit=limit, cursor=cursor),
        )
        return build(shaping.reservation_list, body)
