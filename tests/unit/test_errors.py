import re
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from deskapi_mcp.client import DeskAPIError, DeskAPIUnavailableError
from deskapi_mcp.errors import (
    _TEXTS,
    KNOWN_CODES,
    UNAUTHORIZED_TEXT,
    describe_error,
    short_ref,
    to_tool_error,
)

# Every error code DeskAPI can return, derived from ../deskapi/app with:
#   grep -rn -A3 'APIError(' app      (direct raises; codes are the 2nd argument)
#   grep -rn '_promo_error(' app/services/orders.py   (promo_* codes, all 422)
#   app/errors.py: _HTTP_CODES (not_found, method_not_allowed), validation_error,
#   lock_timeout, internal_error;  app/context.py: invalid_client_header.
# `http_error` (any other Starlette HTTPException) deliberately uses the generic fallback.
# Plus the client's own `unexpected_response` (non-2xx without DeskAPI's error JSON).
DESKAPI_CODES = {
    "unauthorized",
    "forbidden",
    "invalid_client_header",
    "validation_error",
    "invalid_cursor",
    "not_found",
    "method_not_allowed",
    "lock_timeout",
    "internal_error",
    "order_not_found",
    "invalid_date_range",
    "order_not_payable",
    "payment_declined",
    "order_not_paid",
    "receipt_recently_sent",
    "product_unavailable",
    "promo_code_exists",
    "invalid_validity_window",
    "promo_not_found",
    "promo_inactive",
    "promo_not_yet_valid",
    "promo_expired",
    "promo_exhausted",
    "promo_min_order_not_met",
    "order_not_refundable",
    "nothing_to_refund",
    "item_not_in_order",
    "refund_quantity_exceeds_remaining",
    "refund_amount_zero",
    "refund_exceeds_paid",
    "refund_limit_exceeded",
    "idempotency_key_reused",
    "policy_not_found",
    "reservation_not_found",
    "reservation_not_active",
    "insufficient_stock",
}
CLIENT_CODES = {"unexpected_response"}
GENERIC = {"http_error"}

BACKEND_APP = Path(__file__).resolve().parents[3] / "deskapi" / "app"
SENTINEL = "SENTINEL-MESSAGE-FROM-DESKAPI"


def err(status, code, details=None, **kw) -> DeskAPIError:
    return DeskAPIError(status=status, code=code, message=SENTINEL, details=details, **kw)


def test_every_known_code_is_mapped():
    assert DESKAPI_CODES | CLIENT_CODES <= KNOWN_CODES
    assert not (GENERIC & KNOWN_CODES)


@pytest.mark.skipif(not BACKEND_APP.is_dir(), reason="DeskAPI checkout not next to this repo")
def test_codes_grepped_from_backend_are_mapped():
    found: set[str] = set()
    patterns = [
        r'APIError\(\s*\d{3},\s*"([a-z_]+)"',
        r'_promo_error\(\s*"([a-z_]+)"',
        r'error_response\(\s*\d{3},\s*"([a-z_]+)"',
        r'^\s*\d{3}: \("([a-z_]+)",',  # _HTTP_CODES
    ]
    for path in BACKEND_APP.rglob("*.py"):
        src = path.read_text(encoding="utf-8")
        for pat in patterns:
            found.update(re.findall(pat, src, flags=re.MULTILINE))
    assert len(found) >= 30, found
    assert found - GENERIC <= KNOWN_CODES, sorted(found - GENERIC - KNOWN_CODES)
    assert found - GENERIC <= DESKAPI_CODES, "update DESKAPI_CODES in this test"


@pytest.mark.parametrize("code", sorted(DESKAPI_CODES | CLIENT_CODES))
def test_texts_never_use_deskapi_message_and_have_two_sentences(code):
    status = 401 if code == "unauthorized" else 400
    text = describe_error(err(status, code, details=None, hint="HINT", request_id="mcp-ab12"))
    assert SENTINEL not in text and "HINT" not in text
    assert text.count(".") >= 2 or text.count(";") >= 1
    assert "Traceback" not in text


@pytest.mark.parametrize("code", sorted(DESKAPI_CODES))
def test_malformed_details_do_not_break_rendering(code):
    # Call the formatter itself: describe_error would hide a raising formatter behind the
    # generic fallback.
    render = _TEXTS[code]
    for details in (
        None,
        {},
        {"order_id": "x", "errors": "nope", "available": 5, "required_roles": "manager"},
        {"errors": [None, 3, {"field": None}], "available": [None, 1], "product_ids": ["a"]},
        [1, 2],
        "text",
    ):
        text = render(err(409, code, details=details))
        assert isinstance(text, str) and text
        assert "DeskAPI refused the request (" not in describe_error(err(409, code, details))


def test_unauthorized_any_401_is_config_problem():
    for code in ("unauthorized", "something_else"):
        text = describe_error(err(401, code))
        assert text == UNAUTHORIZED_TEXT
    assert "MCP server" in UNAUTHORIZED_TEXT and "operator" in UNAUTHORIZED_TEXT
    assert "not something the user did" in UNAUTHORIZED_TEXT and "Stop" in UNAUTHORIZED_TEXT


def test_forbidden_names_role_and_required():
    text = describe_error(
        err(403, "forbidden", {"required_roles": ["manager", "support"], "role": "analyst"})
    )
    assert "role analyst" in text and "manager or support" in text and "Do not retry" in text


def test_refund_limit_amounts_in_eur():
    text = describe_error(
        err(403, "refund_limit_exceeded", {"limit_cents": 20000, "requested_cents": 25075})
    )
    assert "250.75 EUR" in text and "200.00 EUR" in text
    assert "manager" in text and "nothing was refunded" in text


def test_receipt_recently_sent_uses_retry_after():
    e = err(
        429, "receipt_recently_sent", {"order_id": 7, "retry_after_seconds": 99}, retry_after=120
    )
    text = describe_error(e)
    assert "Wait 120 s" in text and "order 7" in text and "spam" in text
    e2 = err(429, "receipt_recently_sent", {"order_id": 7, "retry_after_seconds": 99})
    assert "Wait 99 s" in describe_error(e2)


def test_insufficient_stock_shows_available():
    text = describe_error(
        err(409, "insufficient_stock", {"product_id": 3, "requested": 9, "available": 2})
    )
    assert "only 2 unit(s)" in text and "9 requested" in text and "product 3" in text


def test_validation_lists_fields_without_input():
    details = {
        "errors": [
            {"field": "body.items.0.quantity", "problem": "Input should be greater than 0"},
            {"field": "query.limit", "problem": "Input should be less than or equal to 50"},
        ]
    }
    text = describe_error(err(422, "validation_error", details))
    assert "items.0.quantity: Input should be greater than 0" in text
    assert "limit: Input should be less than or equal to 50" in text
    assert "body." not in text and "Fix these arguments" in text


def test_validation_caps_list():
    errors = [{"field": f"body.f{i}", "problem": "bad"} for i in range(9)]
    text = describe_error(err(422, "validation_error", {"errors": errors}))
    assert "f4: bad" in text and "f5" not in text and "and 4 more" in text


def test_quantity_exceeds_remaining_both_shapes():
    text = describe_error(
        err(
            422,
            "refund_quantity_exceeds_remaining",
            {"order_item_id": 11, "requested": 3, "remaining": 1},
        )
    )
    assert "line 11" in text and "3 unit(s)" in text and "only 1 remain" in text
    zero = describe_error(
        err(422, "refund_quantity_exceeds_remaining", {"order_item_id": 11, "remaining": 0})
    )
    assert "no units left" in zero
    concurrent = describe_error(err(409, "refund_quantity_exceeds_remaining", {"order_id": 5}))
    assert "Order 5" in concurrent and "fresh preview" in concurrent


def test_refund_exceeds_paid_both_shapes():
    full = describe_error(
        err(
            409,
            "refund_exceeds_paid",
            {
                "order_id": 5,
                "paid_cents": 1000,
                "already_refunded_cents": 600,
                "requested_cents": 500,
            },
        )
    )
    assert "5.00 EUR" in full and "6.00 EUR" in full and "10.00 EUR" in full
    assert "escalate" in full
    concurrent = describe_error(err(409, "refund_exceeds_paid", {"order_id": 5}))
    assert "same time" in concurrent


@pytest.mark.parametrize(
    ("code", "details", "needles"),
    [
        ("order_not_found", {"order_id": 42}, ["Order 42", "search_orders"]),
        ("order_not_refundable", {"order_id": 1, "status": "pending"}, ["status pending"]),
        ("nothing_to_refund", {"order_id": 1, "status": "refunded"}, ["nothing left"]),
        ("item_not_in_order", {"order_id": 1, "order_item_ids": [8, 9]}, ["8, 9", "get_order"]),
        ("refund_amount_zero", {"order_item_ids": [4]}, ["line(s) 4", "0.00 EUR"]),
        ("idempotency_key_reused", {"refund_id": 77}, ["refund 77", "nothing was refunded"]),
        ("order_not_paid", {"order_id": 2, "status": "pending"}, ["not been paid"]),
        ("promo_code_exists", {"code": "SPRING10"}, ["SPRING10 already exists"]),
        ("promo_expired", {"promo_code": "SUMMER"}, ["SUMMER", "expired"]),
        (
            "promo_min_order_not_met",
            {"promo_code": "BIG", "min_order_cents": 5000, "missing_cents": 1234},
            ["50.00 EUR", "12.34 EUR"],
        ),
        ("product_unavailable", {"product_ids": [3]}, ["Product(s) 3"]),
        ("policy_not_found", {"available": ["refunds"]}, ["Available: refunds"]),
        ("reservation_not_found", {"reservation_id": 6}, ["Reservation 6"]),
        ("reservation_not_active", {"status": "expired"}, ["status expired"]),
        (
            "invalid_date_range",
            {"date_from": "2026-02-01", "date_to": "2026-01-01"},
            ["2026-02-01 to 2026-01-01"],
        ),
        ("invalid_cursor", None, ["next_cursor"]),
        ("lock_timeout", None, ["Retry in 1 s"]),
    ],
)
def test_code_specific_details(code, details, needles):
    text = describe_error(err(409, code, details))
    for n in needles:
        assert n in text, (n, text)


def test_internal_error_has_short_ref_only():
    rid = "mcp-0123456789abcdef0123456789abcdef"
    text = describe_error(err(500, "internal_error", {"request_id": rid}, request_id=rid))
    assert "(ref 89abcdef)" in text and rid not in text


def test_short_ref():
    assert short_ref("mcp-<script>x") == "scriptx"
    assert short_ref(None) is None and short_ref("---") is None


def test_unknown_code_falls_back_to_hint_and_message():
    e = DeskAPIError(
        status=418,
        code="teapot\u202e",
        message="I am a teapot",
        hint="Use a kettle.",
        request_id="mcp-1234abcd",
    )
    text = describe_error(e)
    assert "teapot, HTTP 418" in text and "I am a teapot." in text and "Use a kettle." in text
    assert "\u202e" not in text and "(ref 1234abcd)" in text


def test_unknown_code_without_hint_gets_status_advice():
    assert "Wait 30 s" in describe_error(
        DeskAPIError(status=429, code="slow_down", message="", retry_after=30)
    )
    assert "Retry later" in describe_error(DeskAPIError(status=502, code="x", message="m"))


@pytest.mark.parametrize(
    "reason", ["timeout", "unreachable", "server_error", "bad_response", "interrupted", "?"]
)
def test_unavailable_is_short_and_generic(reason):
    exc = DeskAPIUnavailableError(reason, "secret detail http://u:p@host", request_id="mcp-abc")
    text = describe_error(exc)
    assert "secret detail" not in text and "operator" in text and "(ref abc)" in text
    assert len(text) < 250


@pytest.mark.parametrize("reason", ["timeout", "server_error", "bad_response", "interrupted"])
def test_ambiguous_failures_warn_about_writes(reason):
    text = describe_error(DeskAPIUnavailableError(reason, "x"))
    assert "If this was a change (refund, receipt, promo code)" in text
    assert "check its current state before retrying" in text


def test_date_range_reversed():
    text = describe_error(
        err(422, "invalid_date_range", {"date_from": "2026-02-01", "date_to": "2026-01-01"})
    )
    assert "date_from must be on or before date_to" in text and "366" not in text


def test_date_range_too_long_mentions_cap():
    text = describe_error(
        err(422, "invalid_date_range", {"date_from": "2025-01-01", "date_to": "2026-01-02"})
    )
    assert "366 days" in text and "Split the period" in text
    assert "on or before" not in text


@pytest.mark.parametrize(
    "details", [None, {}, {"date_from": "bogus", "date_to": "2026-01-01"}, {"date_from": 1}]
)
def test_date_range_without_usable_details_is_neutral(details):
    text = describe_error(err(422, "invalid_date_range", details))
    assert "366" not in text and "date range is invalid" in text


def test_other_exceptions_are_opaque():
    text = describe_error(RuntimeError("password=hunter2"))
    assert "hunter2" not in text and "internal error" in text


def test_to_tool_error():
    e = to_tool_error(err(404, "order_not_found", {"order_id": 1}))
    assert isinstance(e, ToolError) and "Order 1 does not exist" in str(e)


@pytest.mark.parametrize(
    ("exc", "code", "maybe"),
    [
        (DeskAPIError(409, "nothing_to_refund", "m"), "nothing_to_refund", False),
        (DeskAPIError(500, "internal_error", "m"), "internal_error", True),
        (DeskAPIUnavailableError("timeout", "t"), None, True),
        (DeskAPIUnavailableError("server_error", "t"), None, True),
        (DeskAPIUnavailableError("bad_response", "t"), None, True),
        (DeskAPIUnavailableError("interrupted", "t"), None, True),
        (DeskAPIUnavailableError("unreachable", "t"), None, False),
    ],
)
def test_to_tool_error_keeps_code_and_maybe_applied(exc, code, maybe):
    e = to_tool_error(exc)
    assert isinstance(e, ToolError)
    assert e.code == code and e.maybe_applied is maybe
