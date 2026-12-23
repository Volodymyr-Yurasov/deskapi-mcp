"""The per-request identity (see `identity.py`). Kept apart so that `tools._common` can
read it without an import cycle."""

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from pydantic import SecretStr


@dataclass(frozen=True)
class RequestIdentity:
    """The caller of one MCP request. `deskapi_token` is `None` only for stdio (the client
    then uses `DESKAPI_TOKEN`); over HTTP it is the mapped user's own `dk_` token."""

    user_key: str
    deskapi_token: SecretStr | None = field(default=None, repr=False)
    label: str = ""


STDIO_IDENTITY = RequestIdentity(user_key="stdio", label="stdio")

_identity: contextvars.ContextVar[RequestIdentity | None] = contextvars.ContextVar(
    "deskapi_mcp_identity", default=None
)


def current_identity() -> RequestIdentity:
    """The identity of the request being handled. Fails closed outside a request."""
    identity = _identity.get()
    if identity is None:
        raise RuntimeError("no request identity is set")
    return identity


@contextmanager
def identity_scope(identity: RequestIdentity) -> Iterator[RequestIdentity]:
    token = _identity.set(identity)
    try:
        yield identity
    finally:
        _identity.reset(token)
