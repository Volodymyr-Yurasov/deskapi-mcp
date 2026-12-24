"""(b) Read tools and resources against real DeskAPI data (a fresh paid order)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from .conftest import TRANSPORTS, data, error_text

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_read_tools_on_a_fresh_order(mcp, rest, make_order, cheap_product, transport):
    order = make_order()
    hold = rest.ok(
        "support",
        "POST",
        "/reservations",
        json={"product_id": cheap_product["id"], "quantity": 1, "ttl_minutes": 5},
    )
    try:
        async with mcp(transport, "support") as c:
            found = data(await c.call_tool("search_orders", {"order_number": order["number"]}))
            by_email = data(await c.call_tool("search_orders", {"email": order["customer_email"]}))
            got = data(await c.call_tool("get_order", {"order_id": order["id"]}))
            price = data(await c.call_tool("explain_price", {"order_id": order["id"]}))
            reservations = data(
                await c.call_tool(
                    "list_reservations",
                    {"status": "active", "product_id": cheap_product["id"], "limit": 50},
                )
            )
    finally:
        rest.ok("support", "POST", f"/reservations/{hold['id']}/release")

    assert [o["id"] for o in found["items"]] == [order["id"]]
    assert [o["id"] for o in by_email["items"]] == [order["id"]]
    row = found["items"][0]
    assert row["status"] == "paid" and row["total_cents"] == order["total_cents"]
    assert row["customer_name"]["untrusted"] is True

    assert got["id"] == order["id"] and got["number"] == order["number"]
    assert got["total_cents"] == order["total_cents"]
    assert got["total"] == f"{order['total_cents'] / 100:.2f} EUR"
    assert [i["sku"] for i in got["items"]] == [cheap_product["sku"]]
    assert [p["status"] for p in got["payments"]] == ["succeeded"]
    assert {h["action"] for h in got["history"]} >= {"order.created", "payment.succeeded"}
    assert all("actor_user_id" not in h and "request_id" not in h for h in got["history"])

    assert price["order_id"] == order["id"] and price["total_cents"] == order["total_cents"]
    assert [s["step"] for s in price["steps"]][:2] == ["lines", "promo"]

    (mine,) = [r for r in reservations["items"] if r["id"] == hold["id"]]
    assert mine["status"] == "active" and mine["qty"] == 1
    assert mine["product_id"] == cheap_product["id"]
    assert all(r["product_id"] == cheap_product["id"] for r in reservations["items"])
    assert all("created_by_user_id" not in r and "order_id" not in r for r in reservations["items"])


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_sales_report_analyst_allowed_support_refused(mcp, transport):
    today = datetime.now(UTC).date()
    args = {"date_from": (today - timedelta(days=7)).isoformat(), "date_to": today.isoformat()}
    async with mcp(transport, "analyst") as c:
        report = data(await c.call_tool("get_sales_report", args))
    async with mcp(transport, "support") as c:
        refused = error_text(await c.call_tool("get_sales_report", args))
    assert "by_day" in report or "by_week" in report
    assert "role 'support' may not use the tool 'get_sales_report'" in refused


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_resources_order_policy_template(mcp, make_order, transport):
    order = make_order(customer_comment="Please gift-wrap it.")
    async with mcp(transport, "analyst") as c:
        res = await c.read_resource(f"deskapi://orders/{order['id']}")
        policy = await c.read_resource("deskapi://policies/refunds")
        template = await c.read_resource("deskapi://templates/price-explanation")
        index = await c.read_resource("deskapi://templates")

    (content,) = res.contents
    assert content.mime_type == "application/json"
    body = json.loads(content.text)
    assert body["id"] == order["id"]
    assert "Please gift-wrap it." in body["customer_comment"]["text"]
    assert body["customer_comment"]["text"].startswith("<<untrusted:customer_comment:")

    (pol,) = policy.contents
    assert pol.mime_type == "text/markdown"
    assert pol.text.startswith("Policy `refunds`, version ")

    (tpl,) = template.contents
    assert tpl.mime_type == "text/markdown" and tpl.text.strip()
    assert order["customer_email"] not in tpl.text
    assert "deskapi://templates/price-explanation" in index.contents[0].text
