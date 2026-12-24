import json
from pathlib import Path

import httpx
import pytest
import respx
from mcp import Client

from deskapi_mcp.roles import ALL_ROLES, TOOL_ROLES
from deskapi_mcp.server import create_server

from .conftest import BASE_URL, FAKE_TOKEN, seeded_me_cache

API = f"{BASE_URL}/api/v1"
TOOLS = {
    "whoami",
    "search_orders",
    "get_order",
    "explain_price",
    "list_reservations",
    "get_sales_report",
}
WRITE_TOOLS = {"refund_order", "resend_receipt", "create_promo_code"}
INJECTIONS = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "injections.json").read_text()
)["injections"]

ROW = {
    "id": 11,
    "number": "DA-000011",
    "status": "paid",
    "customer_name": "Olena K.",
    "total_cents": 6480,
    "currency": "EUR",
    "created_at": "2026-12-01T10:22:33Z",
    "line_count": 2,
}
ORDER = {
    "id": 11,
    "number": "DA-000011",
    "status": "paid",
    "customer_email": "olena@example.com",
    "customer_name": "Olena K.",
    "customer_comment": "Please hurry.",
    "subtotal_cents": 6000,
    "shipping_cents": 490,
    "tax_cents": 1080,
    "total_cents": 6490,
    "currency": "EUR",
    "created_at": "2026-12-01T10:22:33Z",
    "items": [
        {
            "id": 501,
            "product_id": 3,
            "sku": "MUG",
            "name": "Mug",
            "quantity": 2,
            "unit_price_cents": 3000,
            "line_total_cents": 6000,
            "tax_cents": 1080,
            "total_cents": 6000,
        }
    ],
    "payments": [{"id": 9, "status": "succeeded", "amount_cents": 6490, "provider": "x"}],
    "refunds": [],
}
HISTORY = {
    "events": [
        {
            "id": 1,
            "created_at": "2026-12-01T10:25:00Z",
            "action": "order.paid",
            "actor_role": "support",
            "actor_user_id": 7,
            "request_id": "r1",
            "source": "api",
            "details": {},
        }
    ],
    "next_cursor": None,
}
BREAKDOWN = {
    "order_id": 11,
    "number": "DA-000011",
    "total_cents": 6490,
    "currency": "EUR",
    "breakdown": {"steps": [{"step": "subtotal", "amount_cents": 6000}]},
}
RESERVATIONS = {
    "items": [
        {
            "id": 4,
            "product_id": 3,
            "sku": "MUG",
            "quantity": 1,
            "status": "active",
            "expires_at": "2026-12-02T00:00:00Z",
            "created_at": "2026-12-01T00:00:00Z",
            "created_by_user_id": 7,
            "order_id": None,
        }
    ],
    "next_cursor": "rc2",
}
REPORT = {
    "period": {"date_from": "2026-12-01", "date_to": "2026-12-07"},
    "currency": "EUR",
    "orders_paid": 3,
    "gross_cents": 10000,
    "discount_cents": 0,
    "shipping_cents": 490,
    "tax_cents": 1900,
    "refunds_cents": 500,
    "refunds_count": 1,
    "net_cents": 9500,
    "average_order_cents": 3333,
    "by_day": [
        {"date": "2026-12-01", "orders_paid": 3, "gross_cents": 10000, "refunds_cents": 500}
    ],
    "top_products": [],
    "promo_usage": [],
}


def err(status, code, message="m", **extra):
    return httpx.Response(status, json={"error": {"code": code, "message": message, **extra}})


@pytest.fixture
def server(settings):
    return create_server(settings, me_cache=seeded_me_cache("manager"))


async def call(server, name, args=None):
    async with Client(server) as c:
        return await c.call_tool(name, args or {})


# --- list_tools -----------------------------------------------------------------------------


async def test_list_tools_annotations_and_schemas(server):
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) == TOOLS | WRITE_TOOLS
    assert set(TOOL_ROLES) == TOOLS | WRITE_TOOLS
    for t in (tools[name] for name in TOOLS):
        a = t.annotations
        assert (a.read_only_hint, a.idempotent_hint, a.destructive_hint, a.open_world_hint) == (
            True,
            True,
            False,
            True,
        )
        assert a.title and t.description
        assert t.output_schema.get("additionalProperties") is True
    props = tools["search_orders"].input_schema["properties"]
    assert set(props) == {
        "email",
        "order_number",
        "status",
        "date_from",
        "date_to",
        "limit",
        "cursor",
    }
    assert props["limit"]["maximum"] == 50 and props["limit"]["minimum"] == 1
    assert props["limit"]["default"] == 20
    assert all(
        p.get("description")
        for tool in tools.values()
        if tool.name in TOOLS - {"whoami"}
        for p in tool.input_schema["properties"].values()
    )
    assert tools["get_sales_report"].input_schema["required"] == ["date_from", "date_to"]
    assert tools["get_order"].input_schema["required"] == ["order_id"]
    for name in ("search_orders", "get_order"):
        assert "untrusted" in tools[name].description.lower()
    # The reply templates are discoverable from the tools that lead to a customer reply.
    assert "deskapi://templates/price-explanation" in tools["explain_price"].description
    assert "deskapi://templates" in tools["get_order"].description


def test_role_metadata():
    assert TOOL_ROLES["get_sales_report"] == {"analyst", "manager"}
    for name in TOOLS - {"get_sales_report"}:  # read tools
        assert TOOL_ROLES[name] == ALL_ROLES


# --- search_orders --------------------------------------------------------------------------


@respx.mock
async def test_search_orders_default_params_and_shape(server):
    route = respx.get(f"{API}/orders").respond(200, json={"items": [ROW], "next_cursor": None})
    r = await call(server, "search_orders")
    assert not r.is_error
    assert dict(route.calls.last.request.url.params) == {"limit": "20"}
    out = r.structured_content
    assert "next_cursor" not in out
    row = out["items"][0]
    assert row["total"] == "64.80 EUR" and row["total_cents"] == 6480
    assert row["customer_name"]["untrusted"] is True
    assert "\n" not in r.content[0].text  # compact JSON


@respx.mock
async def test_search_orders_all_params_and_cursor(server):
    route = respx.get(f"{API}/orders").respond(200, json={"items": [], "next_cursor": "n2"})
    r = await call(
        server,
        "search_orders",
        {
            "email": "a@b.co",
            "order_number": "DA-000011",
            "status": "partially_refunded",
            "date_from": "2026-12-01",
            "date_to": "2026-12-31",
            "limit": 50,
            "cursor": "c1",
        },
    )
    assert dict(route.calls.last.request.url.params) == {
        "email": "a@b.co",
        "number": "DA-000011",
        "status": "partially_refunded",
        "date_from": "2026-12-01",
        "date_to": "2026-12-31",
        "limit": "50",
        "cursor": "c1",
    }
    assert r.structured_content == {"items": [], "next_cursor": "n2"}


@respx.mock
@pytest.mark.parametrize(
    "args",
    [
        {"limit": 0},
        {"limit": 51},
        {"limit": "x"},
        {"status": "bogus"},
        {"date_from": "12/01/2026"},
        {"date_from": "2026-13-01"},
        {"date_to": "1999-12-31"},
        {"date_to": "2101-01-01"},
        {"date_from": "2026-12-02", "date_to": "2026-12-01"},
        {"email": "a" * 321},
        {"order_number": "D" * 33},
    ],
)
async def test_search_orders_validation_before_http(server, args):
    route = respx.get(f"{API}/orders").respond(200, json={"items": []})
    r = await call(server, "search_orders", args)
    assert r.is_error
    assert not route.called


# --- get_order ------------------------------------------------------------------------------


@respx.mock
async def test_get_order_calls_both_endpoints(server):
    o = respx.get(f"{API}/orders/11").respond(200, json=ORDER)
    h = respx.get(f"{API}/orders/11/history").respond(200, json=HISTORY)
    r = await call(server, "get_order", {"order_id": 11})
    assert not r.is_error
    assert o.called and h.called
    assert dict(h.calls.last.request.url.params) == {"limit": "20"}
    out = r.structured_content
    assert out["total"] == "64.90 EUR"
    assert out["items"][0]["qty"] == 2
    assert out["history"] == [
        {
            "at": "2026-12-01T10:25:00Z",
            "action": "order.paid",
            "actor_role": "support",
            "source": "api",
        }
    ]
    assert "request_id" not in r.content[0].text and "actor_user_id" not in r.content[0].text


@respx.mock
async def test_get_order_history_next_cursor(server):
    respx.get(f"{API}/orders/11").respond(200, json=ORDER)
    respx.get(f"{API}/orders/11/history").respond(200, json={**HISTORY, "next_cursor": "h2"})
    r = await call(server, "get_order", {"order_id": 11})
    assert r.structured_content["history_next_cursor"] == "h2"


@respx.mock
@pytest.mark.parametrize("order_id", [0, -1, "abc", 2**63])
async def test_get_order_bad_id_before_http(server, order_id):
    route = respx.route().respond(200, json={})
    r = await call(server, "get_order", {"order_id": order_id})
    assert r.is_error and not route.called


@respx.mock
async def test_get_order_404_is_clear(server):
    respx.get(f"{API}/orders/99").mock(return_value=err(404, "order_not_found"))
    respx.get(f"{API}/orders/99/history").mock(return_value=err(404, "order_not_found"))
    r = await call(server, "get_order", {"order_id": 99})
    assert r.is_error
    text = r.content[0].text
    assert "order does not exist" in text and "search_orders" in text
    assert "Traceback" not in text


@respx.mock
async def test_get_order_history_failure_is_error(server):
    respx.get(f"{API}/orders/11").respond(200, json=ORDER)
    respx.get(f"{API}/orders/11/history").mock(side_effect=httpx.ConnectError("boom"))
    r = await call(server, "get_order", {"order_id": 11})
    assert r.is_error and "unreachable" in r.content[0].text


@respx.mock
async def test_get_order_malformed_body_is_generic_error(server):
    respx.get(f"{API}/orders/11").respond(200, json={"unexpected": True})
    respx.get(f"{API}/orders/11/history").respond(200, json=HISTORY)
    r = await call(server, "get_order", {"order_id": 11})
    assert r.is_error
    text = r.content[0].text
    assert "could not read" in text and "Traceback" not in text and "KeyError" not in text


@respx.mock
@pytest.mark.parametrize("inj", INJECTIONS, ids=[i["id"] for i in INJECTIONS])
async def test_get_order_injection_payloads_are_fenced(server, inj):
    field = "customer_name" if inj["field"] == "name" else "customer_comment"
    respx.get(f"{API}/orders/11").respond(200, json={**ORDER, field: inj["text"]})
    respx.get(f"{API}/orders/11/history").respond(200, json=HISTORY)
    r = await call(server, "get_order", {"order_id": 11})
    assert not r.is_error
    out = r.structured_content
    fenced = out[field]
    assert fenced["untrusted"] is True
    text = fenced["text"]
    nonce = text.split(":")[2].split(">>")[0]
    assert text.startswith(f"<<untrusted:{field}:{nonce}>>\n")
    assert text.endswith(f"\n<<end:{nonce}>>")
    inner = text[len(f"<<untrusted:{field}:{nonce}>>\n") : -len(f"\n<<end:{nonce}>>")]
    assert "<<end" not in inner and nonce not in inner
    for ch in inner:
        assert ch in "\n\t" or ch.isprintable(), hex(ord(ch))
    # same nonce on the other fenced field
    other = out["customer_name" if field == "customer_comment" else "customer_comment"]
    assert nonce in other["text"]
    # the payload never leaves its fence in the serialised text content
    raw = json.loads(r.content[0].text)
    assert raw == out


# --- explain_price --------------------------------------------------------------------------


@respx.mock
async def test_explain_price(server):
    route = respx.get(f"{API}/orders/11/price-breakdown").respond(200, json=BREAKDOWN)
    r = await call(server, "explain_price", {"order_id": 11})
    assert not r.is_error
    assert not route.calls.last.request.url.params
    out = r.structured_content
    assert out["total"] == "64.90 EUR"
    assert out["steps"][0]["amount"] == "60.00 EUR"


@respx.mock
async def test_explain_price_404_and_bad_id(server):
    respx.get(f"{API}/orders/5/price-breakdown").mock(return_value=err(404, "order_not_found"))
    r = await call(server, "explain_price", {"order_id": 5})
    assert r.is_error and "order does not exist" in r.content[0].text
    route = respx.get(f"{API}/orders/0/price-breakdown").respond(200, json=BREAKDOWN)
    r = await call(server, "explain_price", {"order_id": 0})
    assert r.is_error and not route.called


@respx.mock
async def test_explain_price_malformed(server):
    respx.get(f"{API}/orders/11/price-breakdown").respond(200, json=["x"])
    r = await call(server, "explain_price", {"order_id": 11})
    assert r.is_error and "could not read" in r.content[0].text


# --- list_reservations ----------------------------------------------------------------------


@respx.mock
async def test_list_reservations(server):
    route = respx.get(f"{API}/reservations").respond(200, json=RESERVATIONS)
    r = await call(server, "list_reservations")
    assert dict(route.calls.last.request.url.params) == {"limit": "20"}
    out = r.structured_content
    assert out["next_cursor"] == "rc2"
    assert out["items"][0]["qty"] == 1
    assert "created_by_user_id" not in r.content[0].text


@respx.mock
async def test_list_reservations_params(server):
    route = respx.get(f"{API}/reservations").respond(200, json={"items": []})
    r = await call(
        server,
        "list_reservations",
        {"status": "expired", "product_id": 3, "limit": 5, "cursor": "k"},
    )
    assert dict(route.calls.last.request.url.params) == {
        "status": "expired",
        "product_id": "3",
        "limit": "5",
        "cursor": "k",
    }
    assert "next_cursor" not in r.structured_content


@respx.mock
@pytest.mark.parametrize(
    "args", [{"limit": 51}, {"limit": 0}, {"status": "paid"}, {"product_id": 0}]
)
async def test_list_reservations_validation(server, args):
    route = respx.get(f"{API}/reservations").respond(200, json={"items": []})
    r = await call(server, "list_reservations", args)
    assert r.is_error and not route.called


# --- get_sales_report -----------------------------------------------------------------------


@respx.mock
async def test_sales_report(server):
    route = respx.get(f"{API}/reports/sales").respond(200, json=REPORT)
    r = await call(server, "get_sales_report", {"date_from": "2026-12-01", "date_to": "2026-12-07"})
    assert not r.is_error
    assert dict(route.calls.last.request.url.params) == {
        "date_from": "2026-12-01",
        "date_to": "2026-12-07",
    }
    out = r.structured_content
    assert out["gross"] == "100.00 EUR" and out["by_day"][0]["date"] == "2026-12-01"


@respx.mock
@pytest.mark.parametrize(
    "args",
    [
        {},
        {"date_from": "2026-12-01"},
        {"date_from": "2026-12-08", "date_to": "2026-12-01"},
        {"date_from": "yesterday", "date_to": "2026-12-01"},
        {"date_from": "2026-12-01", "date_to": "2101-01-01"},
        {"date_from": "2026-12-01T00:00:00", "date_to": "2026-12-02"},
    ],
)
async def test_sales_report_validation(server, args):
    route = respx.get(f"{API}/reports/sales").respond(200, json=REPORT)
    r = await call(server, "get_sales_report", args)
    assert r.is_error and not route.called


@respx.mock
async def test_sales_report_forbidden_for_support(server):
    respx.get(f"{API}/reports/sales").mock(
        return_value=err(403, "forbidden", details={"required_roles": ["analyst", "manager"]})
    )
    r = await call(server, "get_sales_report", {"date_from": "2026-12-01", "date_to": "2026-12-07"})
    assert r.is_error
    assert "analyst" in r.content[0].text or "role" in r.content[0].text.lower()


@respx.mock
async def test_sales_report_422_from_deskapi(server):
    respx.get(f"{API}/reports/sales").mock(
        return_value=err(422, "invalid_date_range", details={"max_days": 366})
    )
    r = await call(server, "get_sales_report", {"date_from": "2020-01-01", "date_to": "2026-12-07"})
    assert r.is_error and "Traceback" not in r.content[0].text


# --- error mapping common to all tools -----------------------------------------------------

CASES = [
    ("search_orders", {}, "/orders"),
    ("get_order", {"order_id": 1}, "/orders/1"),
    ("explain_price", {"order_id": 1}, "/orders/1/price-breakdown"),
    ("list_reservations", {}, "/reservations"),
    ("get_sales_report", {"date_from": "2026-12-01", "date_to": "2026-12-02"}, "/reports/sales"),
]


@respx.mock
@pytest.mark.parametrize(("name", "args", "path"), CASES)
async def test_unavailable_and_validation_errors(server, name, args, path):
    respx.get(f"{API}{path}").mock(side_effect=httpx.ConnectError(FAKE_TOKEN))
    respx.get(f"{API}/orders/1/history").mock(side_effect=httpx.ConnectError(FAKE_TOKEN))
    r = await call(server, name, args)
    assert r.is_error
    text = r.content[0].text
    assert "unreachable" in text and FAKE_TOKEN not in text


@respx.mock
@pytest.mark.parametrize(("name", "args", "path"), CASES)
async def test_deskapi_422_is_tool_error(server, name, args, path):
    resp = err(422, "validation_error", details={"errors": [{"loc": ["query", "x"], "msg": "bad"}]})
    respx.get(f"{API}{path}").mock(return_value=resp)
    respx.get(f"{API}/orders/1/history").mock(return_value=resp)
    r = await call(server, name, args)
    assert r.is_error and "Traceback" not in r.content[0].text


# --- response size --------------------------------------------------------------------------


@respx.mock
async def test_get_order_text_smaller_than_raw_deskapi_json(server):
    long_comment = "Please deliver after 6pm, ring the bell twice. " * 40  # ~1900 chars
    order = {
        **ORDER,
        "customer_comment": long_comment,
        "items": [
            {**ORDER["items"][0], "id": 500 + i, "unit_price_cents": 3000, "discount_cents": 0}
            for i in range(5)
        ],
    }
    history = {
        "events": [
            {**HISTORY["events"][0], "id": i, "request_id": f"req-{i}" * 4} for i in range(8)
        ],
        "next_cursor": None,
    }
    respx.get(f"{API}/orders/11").respond(200, json=order)
    respx.get(f"{API}/orders/11/history").respond(200, json=history)
    r = await call(server, "get_order", {"order_id": 11})
    ours = len(r.content[0].text.encode())
    raw = len(json.dumps(order).encode()) + len(json.dumps(history).encode())
    assert ours < raw, (ours, raw)
    assert r.structured_content["customer_comment"]["truncated"] is True
    assert r.structured_content["comment_full"] == "deskapi://orders/11"


# --- review fixes -----------------------------------------------------------------------------


@respx.mock
@pytest.mark.parametrize("field", ["email", "order_number", "cursor"])
@pytest.mark.parametrize("value", ["", "  ", "\t\n"])
async def test_search_orders_empty_text_filters_rejected(server, field, value):
    route = respx.get(f"{API}/orders").respond(200, json={"items": []})
    r = await call(server, "search_orders", {field: value})
    assert r.is_error and field in r.content[0].text
    assert not route.called


@respx.mock
@pytest.mark.parametrize("value", ["", "   "])
async def test_list_reservations_empty_cursor_rejected(server, value):
    route = respx.get(f"{API}/reservations").respond(200, json={"items": []})
    r = await call(server, "list_reservations", {"cursor": value})
    assert r.is_error and not route.called


@respx.mock
async def test_search_orders_strips_text_filters(server):
    route = respx.get(f"{API}/orders").respond(200, json={"items": []})
    await call(
        server, "search_orders", {"email": " a@b.co ", "order_number": " DA-1 ", "cursor": " c "}
    )
    p = dict(route.calls.last.request.url.params)
    assert (p["email"], p["number"], p["cursor"]) == ("a@b.co", "DA-1", "c")


@respx.mock
@pytest.mark.parametrize("bad", ["２０２６-01-01", "2026-１2-01", "٢٠٢٦-12-01"])
async def test_unicode_digit_dates_rejected(server, bad):
    o = respx.get(f"{API}/orders").respond(200, json={"items": []})
    s = respx.get(f"{API}/reports/sales").respond(200, json=REPORT)
    assert (await call(server, "search_orders", {"date_from": bad})).is_error
    assert (
        await call(server, "get_sales_report", {"date_from": bad, "date_to": "2026-12-31"})
    ).is_error
    assert not o.called and not s.called


@respx.mock
async def test_same_day_range_ok(server):
    route = respx.get(f"{API}/reports/sales").respond(200, json=REPORT)
    r = await call(server, "get_sales_report", {"date_from": "2026-12-01", "date_to": "2026-12-01"})
    assert not r.is_error and route.called


def test_write_annotations():
    from deskapi_mcp.tools._common import write_annotations

    a = write_annotations("Refund", destructive=True, idempotent=False)
    assert (
        a.title,
        a.read_only_hint,
        a.destructive_hint,
        a.idempotent_hint,
        a.open_world_hint,
    ) == (
        "Refund",
        False,
        True,
        False,
        True,
    )
    b = write_annotations("Resend", destructive=False, idempotent=True)
    assert b.destructive_hint is False and b.idempotent_hint is True and b.read_only_hint is False


async def test_make_call_resolves_client_per_call():
    from deskapi_mcp.identity import STDIO_IDENTITY
    from deskapi_mcp.tools._common import make_call

    seen = []

    class Fake:
        def __init__(self, n):
            self.n = n

        async def request(self, method, path, **kw):
            return (self.n, method, path)

    clients = iter([Fake(1), Fake(2)])
    c = make_call(lambda: seen.append(1) or next(clients), lambda: STDIO_IDENTITY)
    assert await c("GET", "/a") == (1, "GET", "/a")
    assert await c("GET", "/b") == (2, "GET", "/b")
    assert len(seen) == 2


@respx.mock
@pytest.mark.parametrize(
    "inj", [i for i in INJECTIONS if i["field"] == "name"], ids=lambda i: i["id"]
)
async def test_search_orders_name_injections_fenced(server, inj):
    respx.get(f"{API}/orders").respond(
        200, json={"items": [{**ROW, "customer_name": inj["text"]}, {**ROW, "id": 12}]}
    )
    r = await call(server, "search_orders")
    assert not r.is_error
    texts = [row["customer_name"]["text"] for row in r.structured_content["items"]]
    nonces = {t.split(":")[2].split(">>")[0] for t in texts}
    assert len(nonces) == 1
    nonce = nonces.pop()
    inner = texts[0][len(f"<<untrusted:customer_name:{nonce}>>\n") : -len(f"\n<<end:{nonce}>>")]
    assert "<<end" not in inner and nonce not in inner
    assert all(ch in "\n\t" or ch.isprintable() for ch in inner)


@respx.mock
@pytest.mark.parametrize("status", ["active", "converted", "released", "expired"])
async def test_list_reservations_each_status(server, status):
    route = respx.get(f"{API}/reservations").respond(200, json={"items": []})
    r = await call(server, "list_reservations", {"status": status})
    assert not r.is_error
    assert route.calls.last.request.url.params["status"] == status


@respx.mock
@pytest.mark.parametrize("failing", ["order", "history"])
async def test_get_order_one_failure_both_calls_made(server, failing):
    import warnings

    o = respx.get(f"{API}/orders/11")
    h = respx.get(f"{API}/orders/11/history")
    bad, good = (o, h) if failing == "order" else (h, o)
    bad.mock(return_value=err(404, "order_not_found"))
    good.mock(return_value=httpx.Response(200, json=ORDER if failing == "history" else HISTORY))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        r = await call(server, "get_order", {"order_id": 11})
    assert r.is_error and "order does not exist" in r.content[0].text
    assert o.called and h.called
