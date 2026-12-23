"""Shared pieces for tool modules: the one DeskAPI call choke point, annotations, shaping."""

import re
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from deskapi_mcp.client import DeskAPIClient, DeskAPIError, DeskAPIUnavailableError
from deskapi_mcp.errors import to_tool_error

Call = Callable[..., Awaitable[Any]]

MAX_PAGE = 50  # DeskAPI allows 100; PLAN §3.6 keeps responses small
DEFAULT_PAGE = 20
HISTORY_LIMIT = 20
MIN_DATE = date(2000, 1, 1)  # DeskAPI's accepted range
MAX_DATE = date(2100, 12, 31)
MAX_ID = 2**63 - 1

MALFORMED = "DeskAPI returned a response this server could not read. Tell the operator."


def read_only(title: str) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        read_only_hint=True,
        idempotent_hint=True,
        destructive_hint=False,
        open_world_hint=True,
    )


def make_call(holder: dict[str, DeskAPIClient]) -> Call:
    """The choke point: every tool reaches DeskAPI through this. Client failures become
    `ToolError` (isError result) with the texts from `errors.py`."""

    async def call(method: str, path: str, **kwargs: Any) -> Any:
        try:
            return await holder["client"].request(method, path, **kwargs)
        except (DeskAPIError, DeskAPIUnavailableError) as exc:
            raise to_tool_error(exc) from None

    return call


def build(fn: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
    """Run a shaping builder; a malformed DeskAPI body gives a generic error, no traceback."""
    try:
        return fn(*args)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        raise ToolError(MALFORMED) from None


def params(**values: Any) -> dict[str, Any]:
    """Query parameters: only the ones that were provided."""
    return {k: v for k, v in values.items() if v is not None and v != ""}


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_date(name: str, value: str | None) -> str | None:
    """Validate a `YYYY-MM-DD` date in DeskAPI's accepted range before any HTTP call."""
    if value is None:
        return None
    try:
        if not _DATE_RE.fullmatch(value):
            raise ValueError
        d = date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{name} must be a date like 2026-12-31 (YYYY-MM-DD).") from None
    if not MIN_DATE <= d <= MAX_DATE:
        raise ToolError(f"{name} must be between 2000-01-01 and 2100-12-31.")
    return d.isoformat()


def check_range(date_from: str | None, date_to: str | None) -> None:
    if date_from and date_to and date_from > date_to:
        raise ToolError("date_from must not be after date_to.")
