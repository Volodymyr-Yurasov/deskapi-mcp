"""`get_sales_report`."""

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from deskapi_mcp import shaping

from ._common import Call, build, check_range, parse_date, read_only


def register(server: MCPServer, call: Call) -> None:
    @server.tool(
        title="Get sales report",
        annotations=read_only("Get sales report"),
        description=(
            "Sales totals for a date range: orders paid, gross, discounts, shipping, tax, "
            "refunds, net, average order, top products, promo usage, and per-day figures "
            "(per ISO week when the range is over 31 days). Analyst and manager roles only."
        ),
    )
    async def get_sales_report(
        date_from: Annotated[
            str, Field(description="First UTC day, inclusive, YYYY-MM-DD (2000-01-01..2100-12-31).")
        ],
        date_to: Annotated[
            str, Field(description="Last UTC day, inclusive, YYYY-MM-DD (2000-01-01..2100-12-31).")
        ],
    ) -> dict[str, Any]:
        d_from = parse_date("date_from", date_from)
        d_to = parse_date("date_to", date_to)
        check_range(d_from, d_to)
        body = await call(
            "GET",
            "/api/v1/reports/sales",
            params={"date_from": d_from.isoformat(), "date_to": d_to.isoformat()},
        )
        return build(shaping.sales_report, body)
