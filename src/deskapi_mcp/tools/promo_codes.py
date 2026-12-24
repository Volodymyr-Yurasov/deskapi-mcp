"""`create_promo_code`: validated locally (DeskAPI has no dry run for it), previewed without
`confirm`, created with `confirm=true`. Manager only (DeskAPI answers 403 otherwise).

The local rules mirror DeskAPI's `PromoCodeCreate` and its service: code ASCII, stripped,
upper-cased, `^[A-Z0-9_-]{3,32}$`; exactly the value field that matches `kind`; strict
integers; timezone-aware ISO 8601 times in [2000-01-01, 2101-01-01) UTC; valid_to after
valid_from (or after now when valid_from is omitted; DeskAPI re-checks with its own clock).
"""

import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from deskapi_mcp import shaping
from deskapi_mcp.identity import CurrentUserGetter

from ._common import Call, build, write_annotations, write_meta

CODE_RE = re.compile(r"[A-Z0-9_-]{3,32}", re.ASCII)
MAX_AMOUNT_CENTS = 100_000_000
MAX_USES = 1_000_000
MIN_TIME = datetime(2000, 1, 1, tzinfo=UTC)
MAX_TIME = datetime(2101, 1, 1, tzinfo=UTC)  # exclusive

StrictInt = Annotated[int, Field(strict=True)]


def _code(raw: str) -> str:
    msg = "code must be 3-32 characters: letters A-Z, digits, '_' or '-'."
    if not raw.isascii():  # before upper(): 'ﬀ'.upper() == 'FF'
        raise ToolError(msg)
    code = raw.strip().upper()
    if not CODE_RE.fullmatch(code):
        raise ToolError(msg)
    return code


def _time(name: str, raw: str | None) -> datetime | None:
    if raw is None:
        return None
    try:
        if not raw.isascii():
            raise ValueError
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        raise ToolError(
            f"{name} must be an ISO 8601 date-time with a timezone, e.g. 2027-01-31T23:59:59Z."
        ) from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ToolError(f"{name} needs a timezone (Z or +01:00), e.g. 2027-01-31T23:59:59Z.")
    try:
        dt = dt.astimezone(UTC)
    except OverflowError:
        dt = None
    if dt is None or not MIN_TIME <= dt < MAX_TIME:
        raise ToolError(f"{name} must be between 2000-01-01 and 2100-12-31 (UTC).")
    return dt


def _summary(body: dict[str, Any], vf: datetime | None, vt: datetime | None) -> str:
    off = (
        shaping.format_bp(body["percent_bp"])
        if body["kind"] == "percent"
        else shaping.format_money(body["amount_cents"])
    )
    min_order = body.get("min_order_cents") or 0
    scope = f"orders from {shaping.format_money(min_order)}" if min_order else "any order"
    start = shaping.timestamp(vf.isoformat()) if vf else "now"
    end = f"until {shaping.timestamp(vt.isoformat())}" if vt else "with no end date"
    uses = f"max {body['max_uses']} uses" if body.get("max_uses") else "unlimited uses"
    return f"Code {body['code']}: {off} off {scope}, valid from {start} {end}, {uses}."


def register(server: MCPServer, call: Call, *, current_user: CurrentUserGetter) -> None:
    @server.tool(
        title="Create promo code",
        annotations=write_annotations("Create promo code", destructive=False, idempotent=False),
        meta=write_meta(),
        description=(
            "Create a promo code (managers only). Without confirm it only validates the "
            "arguments and returns a preview of exactly what would be created; nothing is "
            "sent. Repeat the same arguments with confirm=true to create it. kind 'percent' "
            "needs percent_bp (basis points: 1000 = 10%), kind 'fixed' needs amount_cents. "
            "Create codes only when the staff member asked for one."
        ),
    )
    async def create_promo_code(
        code: Annotated[
            str,
            Field(
                max_length=64,
                description="3-32 characters A-Z, 0-9, '_' or '-'; upper-cased.",
            ),
        ],
        kind: Annotated[
            Literal["percent", "fixed"],
            Field(description="'percent' (percent_bp) or 'fixed' (amount_cents)."),
        ],
        percent_bp: Annotated[
            StrictInt | None,
            Field(ge=1, le=10_000, description="Discount in basis points, 1..10000 (100%)."),
        ] = None,
        amount_cents: Annotated[
            StrictInt | None,
            Field(
                ge=1,
                le=MAX_AMOUNT_CENTS,
                description="Fixed discount in cents, 1..100000000.",
            ),
        ] = None,
        min_order_cents: Annotated[
            StrictInt | None,
            Field(
                ge=0,
                le=MAX_AMOUNT_CENTS,
                description="Minimum order value in cents (default 0 = any order).",
            ),
        ] = None,
        valid_from: Annotated[
            str | None,
            Field(description="Start, ISO 8601 with timezone (default: now)."),
        ] = None,
        valid_to: Annotated[
            str | None,
            Field(description="End, ISO 8601 with timezone (default: no end)."),
        ] = None,
        max_uses: Annotated[
            StrictInt | None,
            Field(ge=1, le=MAX_USES, description="Usage limit, 1..1000000 (default: none)."),
        ] = None,
        confirm: Annotated[
            bool,
            Field(strict=True, description="false (default): preview only. true: create it."),
        ] = False,
    ) -> dict[str, Any]:
        clean = _code(code)
        me = await current_user()
        if me.role != "manager":
            # Early, friendly refusal from the cached /me role; DeskAPI's 403 is the real guard.
            # The role may be stale (just promoted): drop it so the next call refetches /me.
            current_user.invalidate()
            raise ToolError(
                f"Only managers can create promo codes; you act as role {me.role}. Nothing was "
                "created. Ask a manager to create it."
            )
        if kind == "percent" and (percent_bp is None or amount_cents is not None):
            raise ToolError("kind 'percent' needs percent_bp (1-10000) and no amount_cents.")
        if kind == "fixed" and (amount_cents is None or percent_bp is not None):
            raise ToolError("kind 'fixed' needs amount_cents and no percent_bp.")
        vf = _time("valid_from", valid_from)
        vt = _time("valid_to", valid_to)
        if vt is not None and vt <= (vf or datetime.now(UTC)):
            raise ToolError(
                "valid_to must be later than valid_from (or than now, when valid_from is "
                "omitted). Move valid_to later, or omit it for a code without an end date."
            )
        body: dict[str, Any] = {"code": clean, "kind": kind}
        for name, value in (
            ("percent_bp", percent_bp),
            ("amount_cents", amount_cents),
            ("min_order_cents", min_order_cents),
            ("valid_from", vf and vf.isoformat()),
            ("valid_to", vt and vt.isoformat()),
            ("max_uses", max_uses),
        ):
            if value is not None:
                body[name] = value
        if not confirm:
            return {
                "preview": True,
                "summary": _summary(body, vf, vt),
                "would_create": body,
                "next_step": (
                    "Nothing was created. Show the summary to the staff member; if they agree, "
                    "call create_promo_code again with the same arguments plus confirm=true."
                ),
            }
        created = await call("POST", "/api/v1/promo-codes", json=body)
        return {"outcome": "created", **build(shaping.promo_code, created)}
