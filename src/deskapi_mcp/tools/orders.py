"""`search_orders`, `get_order`, `explain_price`."""

import asyncio
from functools import partial
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from deskapi_mcp import shaping
from deskapi_mcp.untrusted import FENCE_NOTE, MAX_COMMENT, FenceContext

from ._common import (
    DEFAULT_PAGE,
    HISTORY_LIMIT,
    MAX_ID,
    MAX_PAGE,
    Call,
    build,
    check_range,
    params,
    parse_date,
    read_only,
    text_arg,
)

OrderStatus = Literal["pending", "paid", "partially_refunded", "refunded", "cancelled"]
OrderId = Annotated[
    int, Field(ge=1, le=MAX_ID, description="DeskAPI order id (the numeric `id`, not DA-…).")
]


async def fetch_order(
    call: Call, order_id: int, *, max_comment: int = MAX_COMMENT
) -> dict[str, Any]:
    """The order and its first history page as one compact, fenced dict (one FenceContext).
    Shared by `get_order` and the `deskapi://orders/{order_id}` resource."""
    order, history = await asyncio.gather(
        call("GET", f"/api/v1/orders/{order_id}"),
        call("GET", f"/api/v1/orders/{order_id}/history", params={"limit": HISTORY_LIMIT}),
        return_exceptions=True,
    )
    for result in (order, history):
        if isinstance(result, BaseException):
            raise result
    detail = partial(shaping.order_detail, max_comment=max_comment)
    return build(detail, order, history, FenceContext())


def register(server: MCPServer, call: Call) -> None:
    @server.tool(
        title="Search orders",
        annotations=read_only("Search orders"),
        description=(
            "Find orders by customer e-mail, order number, status or date range (newest "
            "first). Returns a page: id, number, status, total, created, line_count, "
            "customer_name; `next_cursor` is present when more pages exist. "
            f"{FENCE_NOTE}"
        ),
    )
    async def search_orders(
        email: Annotated[
            str | None,
            Field(max_length=320, description="Exact customer e-mail (case-insensitive)."),
        ] = None,
        order_number: Annotated[
            str | None, Field(max_length=32, description="Exact order number, e.g. DA-000123.")
        ] = None,
        status: Annotated[
            OrderStatus | None, Field(description="Only orders in this status.")
        ] = None,
        date_from: Annotated[
            str | None,
            Field(description="First UTC day, inclusive, YYYY-MM-DD (2000-01-01..2100-12-31)."),
        ] = None,
        date_to: Annotated[
            str | None,
            Field(description="Last UTC day, inclusive, YYYY-MM-DD (2000-01-01..2100-12-31)."),
        ] = None,
        limit: Annotated[
            int, Field(ge=1, le=MAX_PAGE, description=f"Page size, 1..{MAX_PAGE}.")
        ] = DEFAULT_PAGE,
        cursor: Annotated[
            str | None, Field(description="`next_cursor` from the previous page.")
        ] = None,
    ) -> dict[str, Any]:
        email = text_arg("email", email)
        order_number = text_arg("order_number", order_number)
        cursor = text_arg("cursor", cursor)
        d_from = parse_date("date_from", date_from)
        d_to = parse_date("date_to", date_to)
        check_range(d_from, d_to)
        body = await call(
            "GET",
            "/api/v1/orders",
            params=params(
                email=email,
                number=order_number,
                status=status,
                date_from=d_from and d_from.isoformat(),
                date_to=d_to and d_to.isoformat(),
                limit=limit,
                cursor=cursor,
            ),
        )
        return build(shaping.order_list, body, FenceContext())

    @server.tool(
        title="Get order",
        annotations=read_only("Get order"),
        description=(
            "One order in full: totals, items, payments, refunds, customer e-mail, name and "
            "comment, and the latest history events (`history`, with `history_next_cursor` "
            "if there are more). Customer replies: pick a template from deskapi://templates. "
            f"{FENCE_NOTE}"
        ),
    )
    async def get_order(order_id: OrderId) -> dict[str, Any]:
        return await fetch_order(call, order_id)

    @server.tool(
        title="Explain price",
        annotations=read_only("Explain price"),
        description=(
            "How an order's total was computed: the stored pricing steps (subtotal, discounts, "
            "shipping, tax) in order, with amounts in cents and EUR. Use it to answer "
            "'why is the total X?'. For the customer reply use the template "
            "deskapi://templates/price-explanation."
        ),
    )
    async def explain_price(order_id: OrderId) -> dict[str, Any]:
        body = await call("GET", f"/api/v1/orders/{order_id}/price-breakdown")
        return build(shaping.price_breakdown, body)
