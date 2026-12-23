"""The acting DeskAPI user (`GET /me`), cached per user key.

`make_current_user(call, cache, user_key)` returns an async getter. `user_key` is resolved
on every call, in the same per-request style as `get_client`: with stdio it returns one
constant; the HTTP transport (C6) returns the mapped user's key, so every user gets their
own cache entry (id for the idempotency key and the rate limit, role for early refusals).
DeskAPI's own checks stay the real guard; the role is only used to refuse early.
"""

from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from deskapi_mcp.limits import MeCache
from deskapi_mcp.tools._common import MALFORMED, Call


@dataclass(frozen=True)
class CurrentUser:
    id: int
    role: str
    email: str | None = None
    full_name: str | None = None


def parse_me(body: Any) -> CurrentUser:
    if not isinstance(body, dict):
        raise ToolError(MALFORMED)
    uid, role = body.get("id"), body.get("role")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid < 1:
        raise ToolError(MALFORMED)
    if not isinstance(role, str) or not role:
        raise ToolError(MALFORMED)
    email, name = body.get("email"), body.get("full_name")
    return CurrentUser(
        id=uid,
        role=role,
        email=email if isinstance(email, str) else None,
        full_name=name if isinstance(name, str) else None,
    )


def make_current_user(call: Call, cache: MeCache, user_key: Callable[[], Hashable]):
    async def current_user() -> CurrentUser:
        async def fetch() -> CurrentUser:
            return parse_me(await call("GET", "/api/v1/me"))

        return await cache.get(user_key(), fetch)

    return current_user
