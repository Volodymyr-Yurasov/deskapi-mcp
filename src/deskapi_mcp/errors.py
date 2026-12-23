"""Turning failures into agent-readable tool errors (PLAN §3.4).

Every text reads "What went wrong. What to do next." It is built from DeskAPI's error `code`,
HTTP status, `details` and `Retry-After`, never from DeskAPI's `message` (the client may have
replaced it with a generic fallback). Only unknown codes fall back to DeskAPI's hint/message.
Texts never contain stack traces, tokens or full request ids: where a reference helps the
operator, a short `ref` (last 8 characters of the request id) is appended.

Entry points: `describe_error(exc) -> str` and `to_tool_error(exc) -> ToolError` (raise it from
a tool to get an `isError: true` result).
"""

import re
from collections.abc import Callable
from datetime import date
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from deskapi_mcp.client import DeskAPIError, DeskAPIUnavailableError
from deskapi_mcp.shaping import format_money
from deskapi_mcp.untrusted import clean_label

# --- helpers -----------------------------------------------------------------------------


def _detail(exc: DeskAPIError, key: str) -> Any:
    return exc.details.get(key) if isinstance(exc.details, dict) else None


def _int(exc: DeskAPIError, key: str) -> int | None:
    v = _detail(exc, key)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _str(exc: DeskAPIError, key: str) -> str | None:
    v = _detail(exc, key)
    return clean_label(v, 64) if isinstance(v, str) and v else None


def _ids(exc: DeskAPIError, key: str) -> str | None:
    v = _detail(exc, key)
    if not isinstance(v, list):
        return None
    ids = [str(i) for i in v if isinstance(i, int) and not isinstance(i, bool)]
    return ", ".join(ids[:10]) + (" …" if len(ids) > 10 else "") if ids else None


def _eur(exc: DeskAPIError, key: str) -> str | None:
    v = _int(exc, key)
    return format_money(v) if v is not None else None


def _order(exc: DeskAPIError) -> str:
    oid = _int(exc, "order_id")
    return f"Order {oid}" if oid is not None else "The order"


def _status(exc: DeskAPIError) -> str:
    s = _str(exc, "status")
    return f" (status {s})" if s else ""


_REF_CHARS = re.compile(r"[^A-Za-z0-9]")


def short_ref(request_id: str | None) -> str | None:
    """Last 8 alphanumerics of a request id: enough to find the log line, nothing more."""
    if not isinstance(request_id, str):
        return None
    tail = _REF_CHARS.sub("", request_id.removeprefix("mcp-"))[-8:]
    return tail or None


def _with_ref(text: str, request_id: str | None) -> str:
    ref = short_ref(request_id)
    return f"{text} (ref {ref})" if ref else text


def _retry_seconds(exc: DeskAPIError, key: str | None = None) -> int | None:
    if exc.retry_after is not None:
        return exc.retry_after
    return _int(exc, key) if key else None


# --- per-code texts ----------------------------------------------------------------------

UNAUTHORIZED_TEXT = (
    "DeskAPI rejected the MCP server's own API token (missing, invalid or revoked). This is a "
    "configuration problem of the MCP server, not something the user did. Stop, do not retry, "
    "and tell the user that the operator must give the MCP server a valid DeskAPI token."
)


def _forbidden(exc: DeskAPIError) -> str:
    role = _str(exc, "role")
    required = _detail(exc, "required_roles")
    needs = ""
    if isinstance(required, list) and required:
        needs = "; it needs " + " or ".join(clean_label(str(r), 32) for r in required[:5])
    who = f"role {role}" if role else "the current role"
    return (
        f"DeskAPI refused: {who} is not allowed to do this{needs}. Do not retry; tell the "
        "user this has to be done by someone with the required role."
    )


def _refund_limit(exc: DeskAPIError) -> str:
    req, limit = _eur(exc, "requested_cents"), _eur(exc, "limit_cents")
    amount = f"The refund of {req}" if req else "This refund"
    cap = f" of {limit}" if limit else ""
    return (
        f"{amount} is over the support limit{cap} per refund; nothing was refunded. Do not "
        "split it into smaller refunds. Escalate to a manager, who can make this refund, and "
        "tell the customer it has been escalated (reply template: deskapi://templates/refund-over-limit)."
    )


def _receipt_recent(exc: DeskAPIError) -> str:
    secs = _retry_seconds(exc, "retry_after_seconds")
    wait = f"Wait {secs} s before resending" if secs is not None else "Wait a few minutes"
    return (
        f"A receipt for {_order(exc).lower()} was sent less than 5 minutes ago, so it was not "
        f"sent again. {wait}; meanwhile suggest the customer checks the spam folder."
    )


def _qty_exceeds(exc: DeskAPIError) -> str:
    line = _int(exc, "order_item_id")
    if line is None:  # 409: a concurrent refund changed the remaining units
        return (
            f"{_order(exc)} changed while refunding (another refund was committed at the same "
            "time); nothing was refunded. Re-read the order and make a fresh preview."
        )
    requested, remaining = _int(exc, "requested"), _int(exc, "remaining")
    if remaining == 0:
        return (
            f"Order line {line} has no units left to refund. Remove this line from the request; "
            "the order's refunds show what was already refunded."
        )
    asked = f"{requested} unit(s) were requested but " if requested is not None else ""
    left = f"only {remaining} remain" if remaining is not None else "fewer remain"
    return (
        f"Order line {line}: {asked}{left} refundable. Lower the quantity, or omit it to refund "
        "every remaining unit of the line."
    )


def _exceeds_paid(exc: DeskAPIError) -> str:
    paid = _eur(exc, "paid_cents")
    if paid is None:  # 409: concurrent refund
        return (
            f"{_order(exc)} received another refund at the same time; nothing was refunded. "
            "Re-read the order and make a fresh preview before retrying."
        )
    req, done = _eur(exc, "requested_cents"), _eur(exc, "already_refunded_cents")
    return (
        f"Refunding {req or 'this amount'} would bring refunds of {_order(exc).lower()} "
        f"(already {done or 'some'}) above the {paid} paid; nothing was refunded. The order's "
        "payments and refunds look inconsistent: do not retry, escalate to a manager."
    )


def _insufficient_stock(exc: DeskAPIError) -> str:
    avail, req = _int(exc, "available"), _int(exc, "requested")
    pid = _int(exc, "product_id")
    what = f"product {pid}" if pid is not None else "this product"
    have = f"only {avail} unit(s) are available" if avail is not None else "not enough stock"
    asked = f" ({req} requested)" if req is not None else ""
    return (
        f"Not enough stock of {what}: {have}{asked}. Reserve fewer units, or wait for other "
        "reservations to expire."
    )


def _validation(exc: DeskAPIError) -> str:
    errors = _detail(exc, "errors")
    parts: list[str] = []
    if isinstance(errors, list):
        for e in errors[:5]:
            if not isinstance(e, dict):
                continue
            field = clean_label(str(e.get("field") or e.get("loc") or "?"), 60)
            field = re.sub(r"^(body|query|path|header)\.", "", field)
            problem = clean_label(str(e.get("problem") or e.get("msg") or "invalid"), 120)
            parts.append(f"{field}: {problem}")
        if len(errors) > 5:
            parts.append(f"and {len(errors) - 5} more")
    listed = " Problems: " + "; ".join(parts) + "." if parts else ""
    return f"DeskAPI rejected the request as invalid.{listed} Fix these arguments and retry."


def _promo(what: str, then: str) -> Callable[[DeskAPIError], str]:
    def render(exc: DeskAPIError) -> str:
        code = _str(exc, "promo_code") or _str(exc, "code")
        name = f"Promo code {code}" if code else "The promo code"
        return f"{name} {what}. {then}"

    return render


SALES_REPORT_MAX_DAYS = 366


def _date(exc: DeskAPIError, key: str) -> date | None:
    v = _detail(exc, key)
    if not isinstance(v, str):
        return None
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        return None


def _date_range(exc: DeskAPIError) -> str:
    a, b = _date(exc, "date_from"), _date(exc, "date_to")
    if a is None or b is None:
        return (
            "The date range is invalid. Check date_from and date_to (inclusive whole UTC days) "
            "and retry."
        )
    got = f" (got {a.isoformat()} to {b.isoformat()})"
    if a > b:
        return (
            f"The date range is reversed{got}: date_from must be on or before date_to. Swap "
            "them and retry."
        )
    if (b - a).days + 1 > SALES_REPORT_MAX_DAYS:
        return (
            f"The date range is too long{got}: a sales report covers at most "
            f"{SALES_REPORT_MAX_DAYS} days (inclusive whole UTC days). Split the period into "
            "shorter ranges."
        )
    return (
        f"The date range is invalid{got}. Check date_from and date_to (inclusive whole UTC "
        "days) and retry."
    )


def _product_unavailable(exc: DeskAPIError) -> str:
    ids = _ids(exc, "product_ids")
    what = f"Product(s) {ids}" if ids else "The product(s)"
    return f"{what} do not exist or are no longer sold. Use only available products."


def _promo_min_order(exc: DeskAPIError) -> str:
    minimum, missing = _eur(exc, "min_order_cents"), _eur(exc, "missing_cents")
    need = f" (minimum {minimum})" if minimum else ""
    add = f"Add items worth at least {missing}" if missing else "Add items"
    return _promo(f"needs a larger order{need}", f"{add}, or go on without the promo code.")(exc)


def _refund_zero(exc: DeskAPIError) -> str:
    ids = _ids(exc, "order_item_ids")
    what = f"The requested line(s) {ids} are" if ids else "The requested lines are"
    return (
        f"{what} worth 0.00 EUR on their own, so there is nothing to refund. Refund them "
        "together with other lines, or as part of a full refund."
    )


def _reservation_not_found(exc: DeskAPIError) -> str:
    rid = _int(exc, "reservation_id")
    what = f"Reservation {rid}" if rid is not None else "The reservation"
    return f"{what} does not exist. Use list_reservations to find it."


_TEXTS: dict[str, Callable[[DeskAPIError], str]] = {
    # auth / platform
    "unauthorized": lambda e: UNAUTHORIZED_TEXT,
    "forbidden": _forbidden,
    "invalid_client_header": lambda e: _with_ref(
        "DeskAPI rejected the MCP server's client header. This is a bug in the MCP server, "
        "not in the request: do not retry, tell the operator.",
        e.request_id,
    ),
    "validation_error": _validation,
    "invalid_cursor": lambda e: (
        "The pagination cursor is invalid. Pass next_cursor exactly as returned by the "
        "previous page, or omit it to start from the first page."
    ),
    "not_found": lambda e: _with_ref(
        "DeskAPI does not know this endpoint, which points to a version mismatch between the "
        "MCP server and DeskAPI. Do not retry; tell the operator.",
        e.request_id,
    ),
    "method_not_allowed": lambda e: _with_ref(
        "DeskAPI does not allow this method on the endpoint, which points to a version "
        "mismatch between the MCP server and DeskAPI. Do not retry; tell the operator.",
        e.request_id,
    ),
    "lock_timeout": lambda e: (
        "The order is busy with another request (lock timeout); nothing was changed. Retry in "
        f"{_retry_seconds(e) or 1} s."
    ),
    "internal_error": lambda e: _with_ref(
        "DeskAPI had an internal error. Retry later; if it keeps failing, tell the operator.",
        e.request_id,
    ),
    "unexpected_response": lambda e: _with_ref(
        f"DeskAPI returned an unexpected response (HTTP {e.status}). Tell the operator if it "
        "keeps happening.",
        e.request_id,
    ),
    # orders, payments, receipts
    "order_not_found": lambda e: (
        f"{_order(e)} does not exist. Check the id, or find the order with search_orders by "
        "order number (DA-…) or customer e-mail."
    ),
    "invalid_date_range": _date_range,
    "order_not_payable": lambda e: (
        f"{_order(e)} cannot be paid{_status(e)}. Check it with get_order; a paid order needs "
        "no further payment."
    ),
    "payment_declined": lambda e: (
        f"The payment for {_order(e).lower()} was declined; nothing was charged. Retry the "
        "payment or use another method."
    ),
    "order_not_paid": lambda e: (
        f"{_order(e)} has not been paid{_status(e)}, so there is no receipt to resend. Check "
        "the order with get_order."
    ),
    "receipt_recently_sent": _receipt_recent,
    "product_unavailable": _product_unavailable,
    # promo codes
    "promo_code_exists": _promo(
        "already exists",
        "If an earlier create_promo_code call for this code failed or timed out, it was "
        "probably created then: check it before anything else, and do not create a different "
        "code without asking the staff member.",
    ),
    "invalid_validity_window": lambda e: (
        "valid_to must be later than valid_from (or than now, when valid_from is omitted)"
        + (f"; got {_str(e, 'valid_from')} to {_str(e, 'valid_to')}" if _str(e, "valid_to") else "")
        + ". Move valid_to later, or omit it for a code without an end date."
    ),
    "promo_not_found": _promo(
        "does not exist", "Check the spelling with the customer, or go on without a promo code."
    ),
    "promo_inactive": _promo("has been deactivated", "Go on without a promo code."),
    "promo_not_yet_valid": _promo(
        "is not valid yet", "Go on without it, or wait until it becomes valid."
    ),
    "promo_expired": _promo("has expired", "Go on without a promo code."),
    "promo_exhausted": _promo("has reached its usage limit", "Go on without a promo code."),
    "promo_min_order_not_met": _promo_min_order,
    # refunds
    "order_not_refundable": lambda e: (
        f"{_order(e)} cannot be refunded{_status(e)}: a pending order has not been paid and a "
        "cancelled order has nothing to refund. Do not retry."
    ),
    "nothing_to_refund": lambda e: (
        f"{_order(e)} has nothing left to refund{_status(e)}. Check its existing refunds with "
        "get_order; do not retry."
    ),
    "item_not_in_order": lambda e: (
        f"Item id(s) {_ids(e, 'order_item_ids') or '(unknown)'} are not lines of "
        f"{_order(e).lower()}. Use the item ids that get_order lists for this order."
    ),
    "refund_quantity_exceeds_remaining": _qty_exceeds,
    "refund_amount_zero": _refund_zero,
    "refund_exceeds_paid": _exceeds_paid,
    "refund_limit_exceeded": _refund_limit,
    "idempotency_key_reused": lambda e: (
        "This refund's idempotency key was already used for a different request"
        + (f" (refund {_int(e, 'refund_id')})" if _int(e, "refund_id") is not None else "")
        + "; nothing was refunded. Check the order's refunds with get_order before doing "
        "anything else; do not retry blindly."
    ),
    # policies, reservations
    "policy_not_found": lambda e: (
        "This policy does not exist."
        + (
            f" Available: {', '.join(clean_label(str(p), 32) for p in _detail(e, 'available'))}."
            if isinstance(_detail(e, "available"), list)
            else " Check the policy name."
        )
    ),
    "reservation_not_found": _reservation_not_found,
    "reservation_not_active": lambda e: (
        "The reservation no longer holds stock"
        + (f" (status {_str(e, 'status')})" if _str(e, "status") else "")
        + ", so there is nothing to release. Nothing to do."
    ),
    "insufficient_stock": _insufficient_stock,
}

KNOWN_CODES: frozenset[str] = frozenset(_TEXTS)


def _fallback(exc: DeskAPIError) -> str:
    """Unknown code: use DeskAPI's hint and message, cleaned and capped."""
    code = re.sub(r"[^a-z0-9_]", "", str(exc.code).lower())[:48] or "unknown"
    message = clean_label(exc.message or "", 200)
    hint = clean_label(exc.hint or "", 200)
    if exc.status == 429:
        secs = exc.retry_after
        then = f"Wait {secs} s and retry." if secs is not None else "Wait and retry later."
    elif exc.status >= 500:
        then = "Retry later; if it keeps failing, tell the operator."
    else:
        then = "Do not retry the same request unchanged."
    text = f"DeskAPI refused the request ({code}, HTTP {exc.status})."
    if message:
        text += f" {message.rstrip('.')}."
    text += f" {hint}" if hint else f" {then}"
    return _with_ref(text, exc.request_id)


_MAYBE_APPLIED = (
    "If this was a change (refund, receipt, promo code), check its current state before "
    "retrying; otherwise retry shortly."
)
_UNAVAILABLE = {
    # The request may have reached DeskAPI and been applied: say so.
    "timeout": f"DeskAPI did not respond in time. {_MAYBE_APPLIED}",
    "server_error": f"DeskAPI had an internal error. {_MAYBE_APPLIED}",
    "bad_response": f"DeskAPI returned an unreadable response. {_MAYBE_APPLIED}",
    "interrupted": f"The connection to DeskAPI broke during the request. {_MAYBE_APPLIED}",
    # Connection failed: nothing reached DeskAPI.
    "unreachable": "DeskAPI is unreachable right now. Retry in a minute.",
}


def describe_error(exc: BaseException) -> str:
    """The text of an `isError` tool result for any failure: what went wrong, what to do."""
    if isinstance(exc, DeskAPIUnavailableError):
        text = _UNAVAILABLE.get(exc.reason, "DeskAPI is not available right now. Retry later.")
        return _with_ref(f"{text} If it keeps failing, tell the operator.", exc.request_id)
    if isinstance(exc, DeskAPIError):
        if exc.status == 401:
            return UNAUTHORIZED_TEXT
        render = _TEXTS.get(exc.code)
        if render is None:
            return _fallback(exc)
        try:
            return render(exc)
        except Exception:  # malformed details must never hide the error itself
            return _fallback(exc)
    return "The MCP server hit an internal error. Tell the operator; do not retry in a loop."


class DeskAPIToolError(ToolError):
    """A `ToolError` that remembers what DeskAPI said, so a tool can tell a definite refusal
    (nothing changed) from a failure where the change may have been applied."""

    def __init__(self, text: str, *, code: str | None, status: int | None, maybe_applied: bool):
        super().__init__(text)
        self.code = code
        self.status = status
        self.maybe_applied = maybe_applied


def to_tool_error(exc: BaseException) -> DeskAPIToolError:
    """`raise to_tool_error(exc) from None` inside a tool → `isError: true` result."""
    text = describe_error(exc)
    if isinstance(exc, DeskAPIError):
        return DeskAPIToolError(
            text, code=exc.code, status=exc.status, maybe_applied=exc.status >= 500
        )
    # No usable answer: only a failed connection proves nothing reached DeskAPI.
    reason = getattr(exc, "reason", None)
    return DeskAPIToolError(text, code=None, status=None, maybe_applied=reason != "unreachable")
