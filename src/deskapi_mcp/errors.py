"""Turning client exceptions into agent-readable tool errors.

C1 keeps only the generic rendering; the per-code message table arrives in step C2.
"""

from deskapi_mcp.client import DeskAPIError, DeskAPIUnavailableError


def describe_error(exc: DeskAPIError | DeskAPIUnavailableError) -> str:
    """One human-readable string: what went wrong, then what to do next."""
    if isinstance(exc, DeskAPIUnavailableError):
        return f"{exc} Try again shortly; if it keeps failing, tell the operator."
    parts = [exc.message.rstrip()]
    if parts[0] and parts[0][-1] not in ".!?":
        parts[0] += "."
    if exc.hint:
        parts.append(exc.hint)
    return " ".join(parts)
