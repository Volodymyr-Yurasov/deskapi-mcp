"""`resend_receipt`: no confirm step; DeskAPI allows one resend per order per 5 minutes."""

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from deskapi_mcp import shaping
from deskapi_mcp.untrusted import FenceContext

from ._common import MAX_ID, Call, build, write_annotations, write_meta


def register(server: MCPServer, call: Call) -> None:
    @server.tool(
        title="Resend receipt",
        annotations=write_annotations("Resend receipt", destructive=False, idempotent=False),
        meta=write_meta(),
        description=(
            "Queue the receipt e-mail of a paid order again, to the customer's stored e-mail "
            "address. DeskAPI sends at most one receipt per order per 5 minutes; a second "
            "request in that time is refused with the seconds to wait. Use it only when the "
            "staff member asks for it."
        ),
    )
    async def resend_receipt(
        order_id: Annotated[
            int,
            Field(strict=True, ge=1, le=MAX_ID, description="DeskAPI order id (numeric id)."),
        ],
    ) -> dict[str, Any]:
        body = await call("POST", f"/api/v1/orders/{order_id}/receipt/resend")
        return build(shaping.receipt_resend, body, FenceContext())
