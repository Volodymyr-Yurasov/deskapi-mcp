"""Per-request identity and role visibility (PLAN §3.1, §6 item 12).

Two SDK server middlewares, outermost first:

1. `identity_middleware(resolve)` runs around every inbound MCP message. It resolves the
   caller (stdio: `STDIO_IDENTITY`; HTTP: the `mcp_` bearer the SDK's auth middleware
   verified, found on `ctx.request.scope["user"]`) and sets it as the request's
   `RequestIdentity` for the rest of the chain. The DeskAPI token (`make_call`) and the
   `/me` cache key (`CurrentUserGetter`) both come from that one object.
2. `RoleFilter` (an SDK `MethodMiddleware`) filters `tools/list`, `resources/list`,
   `resources/templates/list` and `prompts/list` by the caller's DeskAPI role (`GET /me`,
   cached 60 s) and `roles.py`, and refuses a hidden tool, resource or prompt called by
   name before its handler runs (so before any DeskAPI call other than `/me`). Names that
   `roles.py` does not know are refused too (fail closed).

Hiding is a convenience, not the boundary: DeskAPI's own 403 stays the real guard. A role
change in DeskAPI shows up after the `/me` cache entry expires (at most 60 s), or at once
after any refusal (the refusal drops the entry). No `list_changed` notification is sent:
the HTTP transport is stateless and stdio has one user.
"""

import hashlib
import logging
import re
from collections.abc import Callable
from typing import Any

from mcp.server import MethodMiddleware
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, CallToolResult, TextContent

from deskapi_mcp.auth import MappedAccessToken
from deskapi_mcp.identity import CurrentUserGetter
from deskapi_mcp.request_identity import (
    STDIO_IDENTITY,
    RequestIdentity,
    current_identity,
    identity_scope,
)
from deskapi_mcp.roles import PROMPT_ROLES, RESOURCE_ROLES, TOOL_ROLES
from deskapi_mcp.untrusted import clean_label

logger = logging.getLogger("deskapi_mcp.access")

Resolver = Callable[[ServerRequestContext[Any, Any]], RequestIdentity | None]


def stdio_identity(_ctx: ServerRequestContext[Any, Any]) -> RequestIdentity:
    return STDIO_IDENTITY


def http_identity(ctx: ServerRequestContext[Any, Any]) -> RequestIdentity | None:
    """The identity mapped from the verified bearer, or `None` (never a fallback)."""
    request = ctx.request
    scope = getattr(request, "scope", None)
    user = scope.get("user") if isinstance(scope, dict) else None
    if not isinstance(user, AuthenticatedUser):
        return None
    token = user.access_token
    if not isinstance(token, MappedAccessToken):
        return None
    # The key also carries a fingerprint of the mapped DeskAPI token: if the registry entry
    # is edited to point at another DeskAPI token, the old cached user is never reused.
    fingerprint = hashlib.sha256(token.deskapi_token.get_secret_value().encode()).hexdigest()
    return RequestIdentity(
        user_key=f"mcp:{token.token_id}:{fingerprint[:16]}",
        deskapi_token=token.deskapi_token,
        label=token.token_name,
    )


def identity_middleware(resolve: Resolver):  # type: ignore[no-untyped-def]
    async def middleware(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        identity = resolve(ctx)
        if identity is None:
            if ctx.request_id is None:  # a notification: nothing to authorise
                return await call_next(ctx)
            raise MCPError(code=INVALID_REQUEST, message="Authentication required.")
        with identity_scope(identity):
            return await call_next(ctx)

    return middleware


def _template_pattern(key: str) -> re.Pattern[str]:
    parts = re.split(r"\{[a-z_]+\}", key)
    return re.compile("[^/]+".join(re.escape(p) for p in parts))


def resource_key(uri: str) -> str | None:
    """The `RESOURCE_ROLES` key a URI falls under (concrete first, like the SDK), or None."""
    if uri in RESOURCE_ROLES and "{" not in uri:
        return uri
    for key in RESOURCE_ROLES:
        if "{" in key and _template_pattern(key).fullmatch(uri):
            return key
    return None


def _needs(roles: frozenset[str]) -> str:
    names = sorted(roles)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def refusal(kind: str, name: str, role: str, roles: frozenset[str]) -> str:
    return (
        f"The DeskAPI role '{clean_label(role, 32)}' may not use the {kind} '{name}'; it needs "
        f"the {_needs(roles)} role. It is hidden for your role. Ask someone with that role, "
        f"or use what this server lists for you."
    )


class RoleFilter(MethodMiddleware):
    """Hide and refuse what the caller's role may not use (see the module docstring)."""

    def __init__(self, current_user: CurrentUserGetter):
        self._current_user = current_user

    async def _list_role(self) -> str:
        try:
            return (await self._current_user()).role
        except ToolError as exc:
            raise MCPError(
                code=INTERNAL_ERROR,
                message=f"Could not check your DeskAPI role, so nothing is listed. {exc}",
            ) from None

    async def on_list_tools(self, ctx, params, call_next):  # type: ignore[no-untyped-def]
        role = await self._list_role()
        result = await call_next(ctx, params)
        tools = [t for t in result.tools if role in TOOL_ROLES.get(t.name, ())]
        return result.model_copy(update={"tools": tools})

    async def on_list_resources(self, ctx, params, call_next):  # type: ignore[no-untyped-def]
        role = await self._list_role()
        result = await call_next(ctx, params)
        kept = [r for r in result.resources if role in RESOURCE_ROLES.get(str(r.uri), ())]
        return result.model_copy(update={"resources": kept})

    async def on_list_resource_templates(self, ctx, params, call_next):  # type: ignore[no-untyped-def]
        role = await self._list_role()
        result = await call_next(ctx, params)
        kept = [
            t for t in result.resource_templates if role in RESOURCE_ROLES.get(t.uri_template, ())
        ]
        return result.model_copy(update={"resource_templates": kept})

    async def on_list_prompts(self, ctx, params, call_next):  # type: ignore[no-untyped-def]
        role = await self._list_role()
        result = await call_next(ctx, params)
        kept = [p for p in result.prompts if role in PROMPT_ROLES.get(p.name, ())]
        return result.model_copy(update={"prompts": kept})

    async def on_call_tool(self, ctx, params, call_next):  # type: ignore[no-untyped-def]
        roles = TOOL_ROLES.get(params.name)
        if roles is None:
            return _tool_error(f"Unknown tool: {clean_label(params.name, 64)}")
        try:
            role = (await self._current_user()).role
        except ToolError as exc:
            return _tool_error(str(exc))
        if role not in roles:
            self._current_user.invalidate()  # a just-promoted user is not refused for the TTL
            logger.info(
                "Refused tool %s for role %s (%s)", params.name, clean_label(role, 32), _who()
            )
            return _tool_error(refusal("tool", params.name, role, roles))
        result = await call_next(ctx, params)
        if params.name in WRITE_TOOLS:
            failed = result.is_error if isinstance(result, CallToolResult) else None
            logger.info(
                "Write tool %s by %s, role %s: %s",
                params.name,
                _who(),
                clean_label(role, 32),
                {True: "error", False: "ok"}.get(failed, "other"),
            )
        return result

    async def on_read_resource(self, ctx, params, call_next):  # type: ignore[no-untyped-def]
        key = resource_key(str(params.uri))
        if key is None:
            raise MCPError(code=INVALID_PARAMS, message="Unknown resource.")
        await self._check(RESOURCE_ROLES[key], "resource", key)
        return await call_next(ctx, params)

    async def on_get_prompt(self, ctx, params, call_next):  # type: ignore[no-untyped-def]
        roles = PROMPT_ROLES.get(params.name)
        if roles is None:
            raise MCPError(
                code=INVALID_PARAMS, message=f"Unknown prompt: {clean_label(params.name, 64)}"
            )
        await self._check(roles, "prompt", params.name)
        return await call_next(ctx, params)

    async def _check(self, roles: frozenset[str], kind: str, name: str) -> None:
        try:
            role = (await self._current_user()).role
        except ToolError as exc:
            raise MCPError(code=INTERNAL_ERROR, message=str(exc)) from None
        if role not in roles:
            self._current_user.invalidate()
            logger.info("Refused %s %s for role %s (%s)", kind, name, clean_label(role, 32), _who())
            raise MCPError(code=INVALID_PARAMS, message=refusal(kind, name, role, roles))


WRITE_TOOLS = frozenset({"refund_order", "resend_receipt", "create_promo_code"})


def _who() -> str:
    """Who is acting, for logs: the token label and user key (never a token value)."""
    identity = current_identity()
    return f"{clean_label(identity.label, 64)} [{identity.user_key}]"


def _tool_error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
