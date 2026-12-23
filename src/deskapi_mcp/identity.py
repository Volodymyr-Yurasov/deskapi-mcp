"""Who is acting: the per-request identity and the DeskAPI user behind it.

`RequestIdentity` is the one per-request object (PLAN §6 item 12). It carries the DeskAPI
token to send (`None`: the client's configured `DESKAPI_TOKEN`, stdio only) and the
`user_key` that names the caller in the `/me` cache. `access.identity_middleware` sets it
in a context variable around every MCP request (stdio: one constant identity; HTTP: the
one mapped from the verified `mcp_` bearer). `tools._common.make_call` takes the token and
`CurrentUserGetter` takes the cache key from that same object, so one user's cached id
and role are never paired with another user's token.

`make_current_user(call, cache)` returns an async getter for the cached `CurrentUser`
(`GET /me`, 60 s): id for the idempotency key and the rate limit, role for the role filter
and early refusals. DeskAPI's own checks stay the real guard.
"""

from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from deskapi_mcp.errors import DeskAPIToolError
from deskapi_mcp.limits import MeCache
from deskapi_mcp.request_identity import (  # noqa: F401 - re-exported
    STDIO_IDENTITY,
    RequestIdentity,
    current_identity,
    identity_scope,
)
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


class CurrentUserGetter:
    """`await current_user()` → cached `CurrentUser`; `invalidate()` drops the acting user's
    entry, so the next call refetches `/me` (after a role-based refusal or a 401/403)."""

    def __init__(
        self,
        call: Call,
        cache: MeCache,
        user_key: Callable[[], Hashable] = lambda: current_identity().user_key,
    ):
        self._call = call
        self._cache = cache
        self._user_key = user_key

    async def __call__(self) -> CurrentUser:
        async def fetch() -> CurrentUser:
            return parse_me(await self._call("GET", "/api/v1/me"))

        return await self._cache.get(self._user_key(), fetch)

    def invalidate(self) -> None:
        self._cache.invalidate(self._user_key())


def make_current_user(call: Call, cache: MeCache) -> CurrentUserGetter:
    """The getter keyed by the current request's `RequestIdentity.user_key`."""
    return CurrentUserGetter(call, cache)


AUTH_REFUSALS = (401, 403)


def invalidating_call(call: Call, current_user: CurrentUserGetter) -> Call:
    """`call` for write tools: a DeskAPI 401/403 means the cached identity or role may be
    stale, so it is dropped before the error is raised."""

    async def wrapped(method: str, path: str, **kwargs: Any) -> Any:
        try:
            return await call(method, path, **kwargs)
        except DeskAPIToolError as exc:
            if exc.status in AUTH_REFUSALS:
                current_user.invalidate()
            raise

    return wrapped
