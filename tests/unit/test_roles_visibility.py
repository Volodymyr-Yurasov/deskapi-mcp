"""Role visibility over stdio / the in-memory client (C6): hide, refuse, DeskAPI's 403 stays."""

import httpx
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError

from deskapi_mcp import roles
from deskapi_mcp.access import resource_key
from deskapi_mcp.client import DeskAPIClient
from deskapi_mcp.identity import STDIO_IDENTITY, identity_scope
from deskapi_mcp.roles import PROMPT_ROLES, RESOURCE_ROLES, TOOL_ROLES
from deskapi_mcp.server import create_server

from .conftest import BASE_URL, seeded_me_cache
from .test_refund_tool import CONFIRM

API = f"{BASE_URL}/api/v1"
ROLES = ("analyst", "support", "manager")

EXPECTED_TOOLS = {
    "analyst": {
        "whoami",
        "search_orders",
        "get_order",
        "explain_price",
        "list_reservations",
        "get_sales_report",
    },
    "support": {
        "whoami",
        "search_orders",
        "get_order",
        "explain_price",
        "list_reservations",
        "refund_order",
        "resend_receipt",
    },
    "manager": set(TOOL_ROLES),
}
EXPECTED_PROMPTS = {
    "analyst": {"weekly_manager_report", "answer_customer_question"},
    "support": {"investigate_double_charge", "answer_customer_question"},
    "manager": set(PROMPT_ROLES),
}


def me_json(role, uid=3):
    return {"id": uid, "role": role, "email": "x@example.com", "full_name": "X"}


def server_for(settings, role, **kw):
    return create_server(settings, me_cache=seeded_me_cache(role), **kw)


async def listing(server):
    async with Client(server) as c:
        tools = {t.name for t in (await c.list_tools()).tools}
        res = {str(r.uri) for r in (await c.list_resources()).resources}
        tmpl = {t.uri_template for t in (await c.list_resource_templates()).resource_templates}
        prompts = {p.name for p in (await c.list_prompts()).prompts}
    return tools, res, tmpl, prompts


@pytest.mark.parametrize("role", ROLES)
async def test_visible_sets_match_roles_py(settings, role):
    tools, res, tmpl, prompts = await listing(server_for(settings, role))
    assert tools == {n for n, r in TOOL_ROLES.items() if role in r} == EXPECTED_TOOLS[role]
    assert prompts == {n for n, r in PROMPT_ROLES.items() if role in r} == EXPECTED_PROMPTS[role]
    assert res == {k for k, r in RESOURCE_ROLES.items() if "{" not in k and role in r}
    assert tmpl == {k for k, r in RESOURCE_ROLES.items() if "{" in k and role in r}


def test_analyst_and_support_exclusions_are_explicit():
    assert not {"refund_order", "resend_receipt", "create_promo_code"} & EXPECTED_TOOLS["analyst"]
    assert not {"create_promo_code", "get_sales_report"} & EXPECTED_TOOLS["support"]


async def test_every_registered_name_has_roles(settings):
    """A tool, resource or prompt missing from roles.py would be hidden from everyone and
    refused (fail closed); keep the maps complete."""
    server = server_for(settings, "manager")
    tools, res, tmpl, prompts = await listing(server)
    registered_tools = {t.name for t in server._tool_manager.list_tools()}
    registered_prompts = {p.name for p in server._prompt_manager.list_prompts()}
    assert registered_tools == set(TOOL_ROLES) == tools
    assert registered_prompts == set(PROMPT_ROLES) == prompts
    assert res | tmpl == set(RESOURCE_ROLES)


def test_resource_key_matching():
    assert resource_key("deskapi://policies/refunds") == "deskapi://policies/refunds"
    assert resource_key("deskapi://templates/double-charge") == "deskapi://templates/double-charge"
    assert resource_key("deskapi://templates/nope") == "deskapi://templates/{name}"
    assert resource_key("deskapi://orders/12") == "deskapi://orders/{order_id}"
    assert resource_key("deskapi://orders/12/x") is None
    assert resource_key("file:///etc/passwd") is None


# --- refusals --------------------------------------------------------------------------------


@pytest.mark.respx(assert_all_called=False)
@pytest.mark.parametrize(
    ("role", "tool", "args"),
    [
        ("analyst", "refund_order", CONFIRM),
        ("analyst", "resend_receipt", {"order_id": 11}),
        ("analyst", "create_promo_code", {"code": "SAVE10", "kind": "percent"}),
        ("support", "create_promo_code", {"code": "SAVE10", "kind": "percent"}),
        ("support", "get_sales_report", {"date_from": "2026-01-01", "date_to": "2026-01-31"}),
    ],
)
async def test_hidden_tool_called_by_name_is_refused_without_deskapi_call(
    settings, respx_mock, role, tool, args
):
    me = respx_mock.get(f"{API}/me").respond(200, json=me_json(role))
    anything = respx_mock.route().respond(500)
    server = create_server(settings)
    async with Client(server) as c:
        r = await c.call_tool(tool, args)
    text = r.content[0].text
    assert r.is_error
    assert f"role '{role}' may not use the tool '{tool}'" in text
    needs = sorted(TOOL_ROLES[tool])
    assert all(n in text for n in needs) and "role" in text
    assert me.call_count == 1 and not anything.called


@pytest.mark.respx(assert_all_called=False)
async def test_refusal_drops_cached_role(settings, respx_mock):
    """After a refusal the role is re-read, so a just-promoted user is not refused for 60 s."""
    me = respx_mock.get(f"{API}/me")
    me.side_effect = [
        httpx.Response(200, json=me_json("analyst")),
        httpx.Response(200, json=me_json("support")),
    ]
    respx_mock.post(f"{API}/orders/11/receipt/resend").respond(202, json={"queued": True})
    async with Client(create_server(settings)) as c:
        r1 = await c.call_tool("resend_receipt", {"order_id": 11})
        r2 = await c.call_tool("resend_receipt", {"order_id": 11})
    assert r1.is_error and not r2.is_error and me.call_count == 2


@pytest.mark.respx(assert_all_called=False)
async def test_unknown_tool_refused_without_any_call(settings, respx_mock):
    anything = respx_mock.route().respond(500)
    async with Client(create_server(settings)) as c:
        r = await c.call_tool("drop_database", {})
    assert r.is_error and "Unknown tool" in r.content[0].text and not anything.called


@pytest.mark.respx(assert_all_called=False)
async def test_hidden_prompt_refused(settings, respx_mock):
    respx_mock.get(f"{API}/me").respond(200, json=me_json("analyst"))
    async with Client(create_server(settings)) as c:
        with pytest.raises(MCPError) as exc:
            await c.get_prompt("investigate_double_charge", {"order_number": "DA-000123"})
    msg = str(exc.value)
    assert "role 'analyst' may not use the prompt 'investigate_double_charge'" in msg
    assert "manager or support" in msg


async def test_hidden_resource_refused(settings, monkeypatch, respx_mock):
    """All resources are open to every role today; prove the hook with a manager-only one."""
    monkeypatch.setitem(roles.RESOURCE_ROLES, "deskapi://policies/refunds", frozenset({"manager"}))
    policy = respx_mock.get(f"{API}/policies/refunds").respond(200, json={})
    server = server_for(settings, "support")
    async with Client(server) as c:
        listed = {str(r.uri) for r in (await c.list_resources()).resources}
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://policies/refunds")
    assert "deskapi://policies/refunds" not in listed
    assert "may not use the resource 'deskapi://policies/refunds'" in str(exc.value)
    assert not policy.called


async def test_unknown_resource_refused(settings):
    async with Client(server_for(settings, "manager")) as c:
        with pytest.raises(MCPError) as exc:
            await c.read_resource("deskapi://secrets/all")
    assert "Unknown resource" in str(exc.value)


# --- /me failures ----------------------------------------------------------------------------


@pytest.mark.respx(assert_all_called=False)
@pytest.mark.parametrize(
    "method", ["list_tools", "list_resources", "list_resource_templates", "list_prompts"]
)
async def test_me_failure_at_list_time_is_an_error_not_an_unfiltered_list(
    settings, respx_mock, method
):
    respx_mock.get(f"{API}/me").respond(
        401, json={"error": {"code": "unauthorized", "message": "m"}}
    )
    async with Client(create_server(settings)) as c:
        with pytest.raises(MCPError) as exc:
            await getattr(c, method)()
    assert "Could not check your DeskAPI role, so nothing is listed" in str(exc.value)


@pytest.mark.respx(assert_all_called=False)
async def test_me_failure_at_call_time_is_tool_error(settings, respx_mock):
    respx_mock.get(f"{API}/me").mock(side_effect=httpx.ConnectError("down"))
    other = respx_mock.get(f"{API}/orders").respond(200, json={"items": []})
    async with Client(create_server(settings)) as c:
        r = await c.call_tool("search_orders", {})
    assert r.is_error and "unreachable" in r.content[0].text and not other.called


@pytest.mark.respx(assert_all_called=False)
async def test_unknown_role_sees_nothing(settings, respx_mock):
    respx_mock.get(f"{API}/me").respond(200, json=me_json("intern"))
    tools, res, tmpl, prompts = await listing(create_server(settings))
    assert tools == res == tmpl == prompts == set()


# --- DeskAPI stays the real guard ------------------------------------------------------------


async def test_deskapi_403_still_mapped_if_filter_is_bypassed(settings, respx_mock):
    """The cached role says support (stale, or a filter bug), the token is really an
    analyst's: the refund reaches DeskAPI, whose 403 is mapped to a clear error."""
    respx_mock.post(f"{API}/orders/11/refunds").respond(
        403,
        json={
            "error": {
                "code": "forbidden",
                "message": "m",
                "details": {"role": "analyst", "required_roles": ["support", "manager"]},
            }
        },
    )
    server = server_for(settings, "support")
    async with Client(server) as c:
        r = await c.call_tool("refund_order", CONFIRM)
    text = r.content[0].text
    assert r.is_error and "role analyst" in text and "support" in text


async def test_filter_disabled_entirely_still_refused_by_deskapi(settings, respx_mock):
    """Call the tool function directly (no middleware at all) as an analyst."""
    respx_mock.get(f"{API}/me").respond(200, json=me_json("support"))
    respx_mock.post(f"{API}/orders/11/refunds").respond(
        403, json={"error": {"code": "forbidden", "message": "m", "details": {"role": "analyst"}}}
    )
    server = create_server(settings, client=DeskAPIClient(settings))
    fn = server._tool_manager.get_tool("refund_order").fn
    with identity_scope(STDIO_IDENTITY), pytest.raises(ToolError) as exc:
        await fn(**CONFIRM)
    assert "role analyst" in str(exc.value)


async def test_promo_tool_keeps_its_own_early_refusal(settings, respx_mock):
    """Defence in depth: the tool still refuses a non-manager without the middleware."""
    respx_mock.get(f"{API}/me").respond(200, json=me_json("support"))
    promos = respx_mock.post(f"{API}/promo-codes")
    server = create_server(settings, client=DeskAPIClient(settings))
    fn = server._tool_manager.get_tool("create_promo_code").fn
    with identity_scope(STDIO_IDENTITY), pytest.raises(ToolError) as exc:
        await fn(code="SAVE10", kind="percent", percent_bp=1000, confirm=True)
    assert "only managers" in str(exc.value).lower() and not promos.called


async def test_names_missing_from_roles_py_are_hidden_and_refused(settings):
    """Fail closed: a tool, prompt or resource template registered without a roles.py
    entry is listed for nobody and refused, and its handler never runs."""
    server = server_for(settings, "manager")
    ran = []

    @server.tool()
    def unlisted_tool() -> str:
        ran.append("tool")
        return "x"

    @server.prompt()
    def unlisted_prompt() -> str:
        ran.append("prompt")
        return "x"

    @server.resource("deskapi://unlisted/{x}")
    def unlisted_resource(x: str) -> str:
        ran.append("resource")
        return "x"

    tools, res, tmpl, prompts = await listing(server)
    assert "unlisted_tool" not in tools and "unlisted_prompt" not in prompts
    assert "deskapi://unlisted/{x}" not in tmpl
    async with Client(server) as c:
        r = await c.call_tool("unlisted_tool", {})
        assert r.is_error and "Unknown tool" in r.content[0].text
        with pytest.raises(MCPError, match="Unknown prompt"):
            await c.get_prompt("unlisted_prompt", {})
        with pytest.raises(MCPError, match="Unknown resource"):
            await c.read_resource("deskapi://unlisted/1")
    assert ran == []


async def test_stdio_logs_name_the_caller(settings, respx_mock, caplog):
    import logging

    respx_mock.get(f"{API}/me").respond(200, json=me_json("analyst"))
    with caplog.at_level(logging.INFO, logger="deskapi_mcp.access"):
        async with Client(create_server(settings)) as c:
            await c.call_tool("refund_order", CONFIRM)
    assert "Refused tool refund_order for role analyst (stdio [stdio])" in caplog.text


async def test_prompt_and_resource_refusal_logs_name_the_caller(
    settings, monkeypatch, respx_mock, caplog
):
    import logging

    monkeypatch.setitem(roles.RESOURCE_ROLES, "deskapi://policies/refunds", frozenset({"manager"}))
    server = server_for(settings, "analyst")
    with caplog.at_level(logging.INFO, logger="deskapi_mcp.access"):
        async with Client(server) as c:
            with pytest.raises(MCPError):
                await c.get_prompt("investigate_double_charge", {"order_number": "DA-000123"})
        server = server_for(settings, "analyst")
        async with Client(server) as c:
            with pytest.raises(MCPError):
                await c.read_resource("deskapi://policies/refunds")
    assert (
        "Refused prompt investigate_double_charge for role analyst (stdio [stdio])" in caplog.text
    )
    assert (
        "Refused resource deskapi://policies/refunds for role analyst (stdio [stdio])"
        in caplog.text
    )
