"""(g) resend_receipt and DeskAPI's 5-minute limit, (h) two HTTP users at the same time."""

import asyncio
import re
import secrets

import pytest

from .conftest import TRANSPORTS, data, error_text, skip_if_refund_limited

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_resend_receipt_then_too_soon(mcp, make_order, transport):
    order = make_order()
    async with mcp(transport, "support") as c:
        first = data(await c.call_tool("resend_receipt", {"order_id": order["id"]}))
        second = error_text(await c.call_tool("resend_receipt", {"order_id": order["id"]}))
    assert first["queued"] is True and first["order_id"] == order["id"]
    assert first["to_email"] == order["customer_email"]
    assert "less than 5 minutes ago" in second
    wait = re.search(r"Wait (\d+) s", second)
    assert wait and 0 < int(wait[1]) <= 300


async def test_two_http_users_concurrently(http_server, users, rest, make_order):
    """Support and manager on one server at once: each sees itself, and each refund lands
    in DeskAPI under its own user. The second support user is used when there is one, so
    this test does not share a refund-limit window with the support refund tests."""
    people = {"support": users["support"][-1], "manager": users["manager"][0]}
    tokens = {role: http_server.issue(f"conc-{role}", user)[1] for role, user in people.items()}
    orders = {role: make_order() for role in people}

    async def session(role):
        oid = orders[role]["id"]
        args = {"order_id": oid, "reason": f"concurrent {role} {secrets.token_hex(3)}"}
        async with http_server.client(tokens[role]) as c:
            me = data(await c.call_tool("whoami", {}))
            preview = data(await c.call_tool("refund_order", args))
            confirm = {**args, "confirm": True, "confirm_amount_cents": preview["amount_cents"]}
            done = await c.call_tool("refund_order", confirm)
            tools = {t.name for t in (await c.list_tools()).tools}
        return me, done, tools

    results = dict(zip(people, await asyncio.gather(*(session(r) for r in people)), strict=True))
    for _, done, _ in results.values():
        skip_if_refund_limited(done, "http")
    for role, (me, done, tools) in results.items():
        assert me["role"] == role and me["id"] == rest.user_id(people[role])
        assert data(done)["outcome"] == "refunded"
        assert ("create_promo_code" in tools) == (role == "manager")
        (created,) = [a for a in rest.audit(orders[role]["id"]) if a["action"] == "refund.created"]
        assert created["actor_user_id"] == rest.user_id(people[role])
        assert created["source"] == "mcp"
