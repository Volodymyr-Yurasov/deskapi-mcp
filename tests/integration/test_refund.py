"""(c) Refund end-to-end as support, (d) the analyst refused by the server and by DeskAPI."""

import secrets

import pytest

from .conftest import TRANSPORTS, data, error_text, refund_limited, skip_if_refund_limited

pytestmark = pytest.mark.integration


def actions(rows, action):
    return [r for r in rows if r["action"] == action]


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_refund_preview_confirm_replay_and_audit(mcp, rest, make_order, transport):
    order = make_order()
    oid = order["id"]
    args = {"order_id": oid, "reason": f"integration test refund {secrets.token_hex(3)}"}
    async with mcp(transport, "support") as c:
        preview = data(await c.call_tool("refund_order", args))
        assert preview["outcome"] == "preview"
        amount = preview["amount_cents"]
        assert amount == order["total_cents"]
        assert preview["confirm_with"] == {
            "order_id": oid,
            "confirm": True,
            "confirm_amount_cents": amount,
        }
        after_preview = rest.order(oid)
        assert after_preview["status"] == "paid" and after_preview["refunded_cents"] == 0
        assert actions(rest.audit(oid), "refund.created") == []

        wrong = data(
            await c.call_tool(
                "refund_order", {**args, "confirm": True, "confirm_amount_cents": amount - 1}
            )
        )
        assert "confirm_refused" in wrong and wrong["outcome"] == "preview"
        assert "confirm_with" not in wrong
        assert rest.order(oid)["refunded_cents"] == 0

        confirm = {**args, "confirm": True, "confirm_amount_cents": amount}
        result = await c.call_tool("refund_order", confirm)
        again = None if refund_limited(result) else await c.call_tool("refund_order", confirm)
    # Skipped outside the client context (inside it, anyio wraps the Skipped exception).
    skip_if_refund_limited(result, transport)
    done = data(result)
    assert done["outcome"] == "refunded"
    assert "amount_differs_from_confirmed" not in done
    assert data(again)["outcome"] == "replayed"

    final = rest.order(oid)
    assert final["status"] == "refunded" and final["refunded_cents"] == amount
    assert len(final["refunds"]) == 1  # the replay made no second refund

    created = actions(rest.audit(oid), "refund.created")
    assert len(created) == 1, "exactly one refund.created (preview and replay add none)"
    assert created[0]["source"] == "mcp"
    assert created[0]["actor_user_id"] == rest.user_id("support")
    assert (created[0]["request_id"] or "").startswith("mcp-")


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_analyst_refund_refused_by_server_then_by_deskapi(mcp, rest, make_order, transport):
    order = make_order()
    oid = order["id"]
    analyst_id = rest.user_id("analyst")
    async with mcp(transport, "analyst") as c:
        tools = {t.name for t in (await c.list_tools()).tools}
        r = await c.call_tool(
            "refund_order",
            {"order_id": oid, "reason": "analyst try", "confirm": True, "confirm_amount_cents": 1},
        )
    assert "refund_order" not in tools
    assert "role 'analyst' may not use the tool 'refund_order'" in error_text(r)
    # The filter refused before any DeskAPI refund call: no refund.denied row for it.
    assert not [a for a in actions(rest.audit(oid), "refund.denied")]
    assert rest.order(oid)["refunded_cents"] == 0

    # DeskAPI's own guard, called directly (as the filter would have, had it a bug).
    direct = rest.request(
        "analyst",
        "POST",
        f"/orders/{oid}/refunds",
        json={"reason": "analyst direct call"},
        headers={"Idempotency-Key": f"it-{secrets.token_hex(8)}"},
    )
    assert direct.status_code == 403
    denied = actions(rest.audit(oid), "refund.denied")
    assert [d["actor_user_id"] for d in denied] == [analyst_id]
    assert denied[0]["source"] == "api"
    assert rest.order(oid)["refunded_cents"] == 0
