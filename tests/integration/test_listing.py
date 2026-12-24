"""(a) Per role and transport: what is listed matches `roles.py` exactly; whoami is right."""

import pytest

from deskapi_mcp.roles import PROMPT_ROLES, RESOURCE_ROLES, TOOL_ROLES

from .conftest import ROLES, TRANSPORTS, data

pytestmark = pytest.mark.integration


def allowed(table, role):
    return {name for name, roles in table.items() if role in roles}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_lists_match_roles_and_whoami(mcp, dk, rest, transport, role):
    async with mcp(transport, role) as c:
        tools = {t.name for t in (await c.list_tools()).tools}
        prompts = {p.name for p in (await c.list_prompts()).prompts}
        resources = {str(r.uri) for r in (await c.list_resources()).resources}
        templates = {t.uri_template for t in (await c.list_resource_templates()).resource_templates}
        me = data(await c.call_tool("whoami", {}))
    assert tools == allowed(TOOL_ROLES, role)
    assert prompts == allowed(PROMPT_ROLES, role)
    assert resources | templates == allowed(RESOURCE_ROLES, role)
    assert me["role"] == role
    assert me["email"] == dk[role].email
    assert me["id"] == rest.user_id(role)
