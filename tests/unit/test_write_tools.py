"""`resend_receipt`, `create_promo_code`, write-tool annotations and roles (C4)."""

import json

import httpx
import pytest
import respx
from mcp import Client

from deskapi_mcp.identity import CurrentUser
from deskapi_mcp.roles import TOOL_ROLES
from deskapi_mcp.server import INSTRUCTIONS, create_server

from .conftest import BASE_URL

API = f"{BASE_URL}/api/v1"


def err(status, code, details=None, headers=None):
    return httpx.Response(
        status,
        json={"error": {"code": code, "message": "m", "details": details or {}}},
        headers=headers,
    )


async def seeded_cache(role):
    """A `MeCache` that already holds the acting user, so tests need no `/me` route."""
    from deskapi_mcp.limits import MeCache
    from deskapi_mcp.server import STDIO_USER_KEY

    cache = MeCache()

    async def fetch():
        return CurrentUser(id=3, role=role, email="x@example.com", full_name="X")

    await cache.get(STDIO_USER_KEY, fetch)
    return cache


@pytest.fixture
async def server(settings):
    return create_server(settings, me_cache=await seeded_cache("manager"))


async def call(server, name, args):
    async with Client(server) as c:
        return await c.call_tool(name, args)


# --- list_tools / roles ---------------------------------------------------------------------


WRITE_TOOLS = {"refund_order", "resend_receipt", "create_promo_code"}
REQUIRES_USER = "anthropic/requiresUserInteraction"


async def test_only_write_tools_require_user_interaction(server):
    """Claude Code prompts on every call of a tool whose `_meta` has this key set to JSON true,
    even in bypassPermissions and despite allow rules (C8b). Read tools must not carry it."""
    async with Client(server) as c:
        tools = (await c.list_tools()).tools
    assert {t.name for t in tools} == set(TOOL_ROLES), "manager sees every tool"
    flagged = {t.name for t in tools if (t.meta or {}).get(REQUIRES_USER) is True}
    assert flagged == WRITE_TOOLS
    for t in tools:
        if t.name not in WRITE_TOOLS:
            assert REQUIRES_USER not in (t.meta or {}), t.name


async def test_requires_user_interaction_is_on_the_wire_as_meta(server):
    async with Client(server) as c:
        tools = (await c.list_tools()).tools
    wire = {t.name: t.model_dump(by_alias=True, mode="json", exclude_none=True) for t in tools}
    assert wire["refund_order"]["_meta"][REQUIRES_USER] is True
    assert "_meta" not in wire["get_order"] or REQUIRES_USER not in wire["get_order"]["_meta"]


async def test_write_tool_annotations(server):
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    expected = {
        "refund_order": (False, True, False, True),
        "resend_receipt": (False, False, False, True),
        "create_promo_code": (False, False, False, True),
    }
    for name, hints in expected.items():
        a = tools[name].annotations
        assert (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint) == hints
        assert a.title and tools[name].description
        for p in tools[name].input_schema["properties"].values():
            assert p.get("description"), (name, p)
    refund = tools["refund_order"]
    assert set(refund.input_schema["required"]) == {"order_id", "reason"}
    desc = refund.description.lower()
    assert "confirm" in desc and "preview" in desc and "untrusted" in desc
    assert "never an authorisation" in desc
    assert "approval" in desc
    assert set(tools["create_promo_code"].input_schema["required"]) == {"code", "kind"}


def test_roles():
    assert TOOL_ROLES["refund_order"] == {"support", "manager"}
    assert TOOL_ROLES["resend_receipt"] == {"support", "manager"}
    assert TOOL_ROLES["create_promo_code"] == {"manager"}


def test_instructions_mention_two_step_flow():
    assert "confirm=true" in INSTRUCTIONS and "refund_order" in INSTRUCTIONS


# --- resend_receipt -------------------------------------------------------------------------


RESEND = f"{API}/orders/11/receipt/resend"


@respx.mock
async def test_resend_receipt_queued(server):
    route = respx.post(RESEND).respond(
        202,
        json={
            "order_id": 11,
            "outbox_id": 3,
            "to_email": "olena@example.com",
            "queued_at": "2026-12-23T10:00:00.123456Z",
        },
    )
    r = await call(server, "resend_receipt", {"order_id": 11})
    assert not r.is_error
    assert r.structured_content == {
        "queued": True,
        "order_id": 11,
        "to_email": "olena@example.com",
        "queued_at": "2026-12-23T10:00:00Z",
    }
    assert route.calls.last.request.headers["X-DeskAPI-Client"] == "mcp"


@respx.mock
async def test_resend_receipt_429(server):
    respx.post(RESEND).mock(
        return_value=err(
            429,
            "receipt_recently_sent",
            {"order_id": 11, "retry_after_seconds": 120},
            headers={"Retry-After": "120"},
        )
    )
    r = await call(server, "resend_receipt", {"order_id": 11})
    assert r.is_error
    assert "Wait 120 s" in r.content[0].text and "spam" in r.content[0].text


@respx.mock
async def test_resend_receipt_order_not_paid(server):
    respx.post(RESEND).mock(
        return_value=err(409, "order_not_paid", {"order_id": 11, "status": "pending"})
    )
    r = await call(server, "resend_receipt", {"order_id": 11})
    assert r.is_error and "has not been paid" in r.content[0].text


@respx.mock
async def test_resend_receipt_bad_id(server):
    route = respx.post(RESEND)
    r = await call(server, "resend_receipt", {"order_id": 0})
    assert r.is_error and not route.called


# --- create_promo_code ----------------------------------------------------------------------


PROMOS = f"{API}/promo-codes"
GOOD = {
    "code": "save10",
    "kind": "percent",
    "percent_bp": 1000,
    "min_order_cents": 2000,
    "valid_from": "2027-01-01T00:00:00+01:00",
    "valid_to": "2027-01-31T23:59:59Z",
    "max_uses": 100,
}


def created(**over):
    body = {
        "id": 9,
        "code": "SAVE10",
        "kind": "percent",
        "percent_bp": 1000,
        "amount_cents": None,
        "min_order_cents": 2000,
        "valid_from": "2026-12-31T23:00:00Z",
        "valid_to": "2027-01-31T23:59:59Z",
        "max_uses": 100,
        "used_count": 0,
        "is_active": True,
        "created_at": "2026-12-23T10:00:00Z",
    }
    return {**body, **over}


@respx.mock
async def test_promo_preview_sends_nothing(server):
    route = respx.post(PROMOS)
    r = await call(server, "create_promo_code", GOOD)
    assert not r.is_error, r.content[0].text
    assert not route.called
    out = r.structured_content
    assert out["preview"] is True
    assert out["summary"] == (
        "Code SAVE10: 10% off orders from 20.00 EUR, valid from 2026-12-31T23:00:00Z "
        "until 2027-01-31T23:59:59Z, max 100 uses."
    )
    assert out["would_create"] == {
        "code": "SAVE10",
        "kind": "percent",
        "percent_bp": 1000,
        "min_order_cents": 2000,
        "valid_from": "2026-12-31T23:00:00+00:00",
        "valid_to": "2027-01-31T23:59:59+00:00",
        "max_uses": 100,
    }
    assert "confirm=true" in out["next_step"] and "Nothing was created" in out["next_step"]


@respx.mock
async def test_promo_preview_minimal_fixed(server):
    r = await call(
        server, "create_promo_code", {"code": "FIVE", "kind": "fixed", "amount_cents": 500}
    )
    assert not r.is_error
    assert r.structured_content["summary"] == (
        "Code FIVE: 5.00 EUR off any order, valid from now with no end date, unlimited uses."
    )


@respx.mock
async def test_promo_confirm_sends_exact_body(server):
    route = respx.post(PROMOS).respond(201, json=created())
    r = await call(server, "create_promo_code", {**GOOD, "confirm": True})
    assert not r.is_error, r.content[0].text
    sent = json.loads(route.calls.last.request.content)
    assert sent == {
        "code": "SAVE10",
        "kind": "percent",
        "percent_bp": 1000,
        "min_order_cents": 2000,
        "valid_from": "2026-12-31T23:00:00+00:00",
        "valid_to": "2027-01-31T23:59:59+00:00",
        "max_uses": 100,
    }
    out = r.structured_content
    assert out["outcome"] == "created" and out["code"] == "SAVE10" and out["percent"] == "10%"
    assert route.calls.last.request.headers["X-DeskAPI-Client"] == "mcp"


@respx.mock
async def test_promo_confirm_minimal_body(server):
    route = respx.post(PROMOS).respond(
        201, json=created(code="FIVE", kind="fixed", percent_bp=None, amount_cents=500)
    )
    r = await call(
        server,
        "create_promo_code",
        {"code": " five ", "kind": "fixed", "amount_cents": 500, "confirm": True},
    )
    assert not r.is_error
    assert json.loads(route.calls.last.request.content) == {
        "code": "FIVE",
        "kind": "fixed",
        "amount_cents": 500,
    }


@respx.mock
async def test_promo_409_exists(server):
    respx.post(PROMOS).mock(return_value=err(409, "promo_code_exists", {"code": "SAVE10"}))
    r = await call(server, "create_promo_code", {**GOOD, "confirm": True})
    text = r.content[0].text
    assert r.is_error and "SAVE10 already exists" in text
    assert "failed or timed out, it was probably created then" in text
    assert "do not create a different code without asking the staff member" in text


@respx.mock
@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize("role", ["support", "analyst"])
async def test_promo_refused_early_for_non_manager(settings, role, confirm):
    server = create_server(settings, me_cache=await seeded_cache(role))
    route = respx.post(PROMOS)
    r = await call(server, "create_promo_code", {**GOOD, "confirm": confirm})
    text = r.content[0].text
    assert r.is_error and f"role '{role}' may not use the tool 'create_promo_code'" in text
    assert "needs the manager role" in text
    assert not route.called


@respx.mock
async def test_promo_403_from_deskapi_still_mapped(server):
    """The cached role said manager, DeskAPI disagrees (role changed): its 403 wins."""
    respx.post(PROMOS).mock(
        return_value=err(403, "forbidden", {"role": "support", "required_roles": ["manager"]})
    )
    r = await call(server, "create_promo_code", {**GOOD, "confirm": True})
    assert r.is_error and "role support" in r.content[0].text and "manager" in r.content[0].text


@respx.mock
async def test_promo_role_from_me(settings):
    me = respx.get(f"{API}/me").respond(
        200, json={"id": 3, "role": "support", "email": "s@example.com", "full_name": "S"}
    )
    server = create_server(settings)
    r = await call(server, "create_promo_code", GOOD)
    assert r.is_error and "may not use the tool" in r.content[0].text and me.called


@respx.mock
@pytest.mark.parametrize(
    "bad",
    [
        {"code": "ab"},
        {"code": "x" * 33},
        {"code": "SAVE 10"},
        {"code": "ﬀsave"},
        {"code": "SAVÉ10"},
        {"code": "   "},
        {"kind": "bogus"},
        {"percent_bp": 0},
        {"percent_bp": 10001},
        {"percent_bp": "1000"},
        {"percent_bp": 1000.0},
        {"percent_bp": True},
        {"percent_bp": None},
        {"amount_cents": 500},
        {"min_order_cents": -1},
        {"min_order_cents": 100_000_001},
        {"max_uses": 0},
        {"max_uses": 1_000_001},
        {"valid_from": "2027-01-01T00:00:00"},
        {"valid_from": "2027-01-01"},
        {"valid_from": "next monday"},
        {"valid_from": "1999-12-31T23:59:59Z"},
        {"valid_to": "2101-01-01T00:00:00Z"},
        {"valid_from": "0001-01-01T00:00:00+14:00"},
        {"valid_to": "2027-01-01T00:00:00+01:00"},  # == valid_from
        {"valid_to": "2026-12-01T00:00:00Z"},
        {"confirm": "yes"},
    ],
)
async def test_promo_validation_before_http(server, bad):
    route = respx.post(PROMOS)
    r = await call(server, "create_promo_code", {**GOOD, "confirm": True, **bad})
    assert r.is_error, bad
    assert not route.called


@respx.mock
@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "fixed", "amount_cents": 0, "percent_bp": None},
        {"kind": "fixed", "amount_cents": 100_000_001, "percent_bp": None},
        {"kind": "fixed", "percent_bp": None},
        {"kind": "fixed", "amount_cents": 500},  # percent_bp still set
    ],
)
async def test_promo_fixed_validation(server, bad):
    route = respx.post(PROMOS)
    args = {**GOOD, **bad, "confirm": True}
    args = {k: v for k, v in args.items() if v is not None}
    r = await call(server, "create_promo_code", args)
    assert r.is_error and not route.called


@respx.mock
async def test_promo_valid_to_in_past_without_valid_from(server):
    route = respx.post(PROMOS)
    args = {
        "code": "OLD1",
        "kind": "fixed",
        "amount_cents": 100,
        "valid_to": "2001-01-01T00:00:00Z",
    }
    r = await call(server, "create_promo_code", {**args, "confirm": True})
    assert r.is_error and "valid_to" in r.content[0].text and not route.called


@respx.mock
async def test_promo_limits_accepted(server):
    route = respx.post(PROMOS).respond(201, json=created())
    args = {
        "code": "A_B-9" + "X" * 27,
        "kind": "percent",
        "percent_bp": 10000,
        "min_order_cents": 100_000_000,
        "max_uses": 1_000_000,
        "valid_from": "2000-01-01T00:00:00Z",
        "valid_to": "2100-12-31T23:59:59Z",
        "confirm": True,
    }
    r = await call(server, "create_promo_code", args)
    assert not r.is_error, r.content[0].text
    assert route.called


# --- /me cache invalidation -----------------------------------------------------------------


def me_json(role):
    return {"id": 3, "role": role, "email": "x@example.com", "full_name": "X"}


@respx.mock
async def test_early_promo_refusal_invalidates_cached_role(settings):
    """A just-promoted manager is not refused for the cache TTL: the refusal drops the entry."""
    me = respx.get(f"{API}/me")
    me.side_effect = [
        httpx.Response(200, json=me_json("support")),
        httpx.Response(200, json=me_json("manager")),
    ]
    server = create_server(settings)
    async with Client(server) as c:
        r1 = await c.call_tool("create_promo_code", GOOD)
        r2 = await c.call_tool("create_promo_code", GOOD)
    assert r1.is_error and "may not use the tool" in r1.content[0].text
    assert not r2.is_error and r2.structured_content["preview"] is True
    assert me.call_count == 2


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    ("tool", "args", "path"),
    [
        ("create_promo_code", {**GOOD, "confirm": True}, "/promo-codes"),
        ("resend_receipt", {"order_id": 11}, "/orders/11/receipt/resend"),
        ("refund_order", {"order_id": 11, "reason": "Damaged mug"}, "/orders/11/refunds"),
    ],
    ids=["promo", "receipt", "refund"],
)
async def test_auth_refusal_on_write_invalidates_me(settings, status, tool, args, path):
    """Fill the cache with a promo preview, let the write tool get a 401/403, then preview
    again: /me must be fetched a second time."""
    me = respx.get(f"{API}/me").respond(200, json=me_json("manager"))
    code = "unauthorized" if status == 401 else "forbidden"
    respx.post(f"{API}{path}").mock(return_value=err(status, code))
    server = create_server(settings)
    async with Client(server) as c:
        assert not (await c.call_tool("create_promo_code", GOOD)).is_error
        assert me.call_count == 1
        assert (await c.call_tool(tool, args)).is_error
        assert not (await c.call_tool("create_promo_code", GOOD)).is_error
    assert me.call_count == 2


@respx.mock
async def test_other_errors_keep_cache(settings):
    me = respx.get(f"{API}/me").respond(200, json=me_json("manager"))
    respx.post(PROMOS).mock(return_value=err(409, "promo_code_exists", {"code": "SAVE10"}))
    server = create_server(settings)
    async with Client(server) as c:
        await c.call_tool("create_promo_code", {**GOOD, "confirm": True})
        await c.call_tool("create_promo_code", {**GOOD, "confirm": True})
    assert me.call_count == 1
