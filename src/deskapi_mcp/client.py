"""Async client for the DeskAPI REST backend.

Every request carries the bearer token, `X-DeskAPI-Client: mcp` and a fresh
`X-Request-ID: mcp-<uuid hex>`. Failures become one of two exceptions:

- `DeskAPIError`: DeskAPI answered with its error JSON (or any non-2xx we can still attribute).
- `DeskAPIUnavailableError`: we got no usable answer (network, timeout, non-JSON 5xx/2xx).
  Its message is generic and never contains the token, response bodies or stack traces.
"""

import logging
import uuid
from http.cookiejar import CookieJar, DefaultCookiePolicy
from types import TracebackType
from typing import Any, Self

import httpx
from pydantic import SecretStr

from deskapi_mcp.config import TOKEN_RE, Settings

logger = logging.getLogger("deskapi_mcp.client")

CLIENT_HEADER = "X-DeskAPI-Client"
REQUEST_ID_HEADER = "X-Request-ID"
CLIENT_NAME = "mcp"
_RESERVED_HEADERS = {"authorization", CLIENT_HEADER.lower(), REQUEST_ID_HEADER.lower()}


class DeskAPIError(Exception):
    """DeskAPI returned an error. Fields mirror its `{"error": {...}}` body."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        hint: str | None = None,
        details: Any = None,
        request_id: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details
        self.request_id = request_id
        self.retry_after = retry_after

    def __repr__(self) -> str:
        return f"DeskAPIError(status={self.status}, code={self.code!r}, message={self.message!r})"


class DeskAPIUnavailableError(Exception):
    """No usable answer from DeskAPI.

    `reason`: timeout, unreachable, bad_response or server_error.
    """

    def __init__(self, reason: str, message: str, request_id: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.request_id = request_id


def _parse_retry_after(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return max(0, int(value.strip()))
    except ValueError:
        return None


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


class DeskAPIClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        self._token = settings.deskapi_token.get_secret_value()
        self._http = httpx.AsyncClient(
            base_url=settings.deskapi_url,
            timeout=httpx.Timeout(settings.request_timeout, connect=settings.connect_timeout),
            transport=transport,
            follow_redirects=False,
            # One pooled client serves every user over HTTP: never keep cookies, so a
            # Set-Cookie for one user cannot ride along on another user's request.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        token: SecretStr | str | None = None,
    ) -> Any:
        return await self.request("GET", path, params=params, headers=headers, token=token)

    async def post(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        token: SecretStr | str | None = None,
    ) -> Any:
        return await self.request(
            "POST", path, params=params, json=json, headers=headers, token=token
        )

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        token: SecretStr | str | None = None,
    ) -> Any:
        """Send a request and return the parsed JSON body of a 2xx answer.

        `token` overrides the configured default for this call only, so one pooled
        connection serves many users (HTTP transport, step C6).
        """
        if token is None:
            bearer = self._token
        elif isinstance(token, SecretStr):
            bearer = token.get_secret_value()
        else:
            bearer = token
        if token is not None and not TOKEN_RE.fullmatch(bearer):
            # Programming error: never sent, never echoed.
            raise ValueError("per-call token has an invalid format")
        if not bearer:
            # HTTP mode has no default token: a call without the mapped user's token is a
            # bug and must not go out unauthenticated or with someone else's token.
            raise ValueError("no DeskAPI token for this request")
        request_id = f"mcp-{uuid.uuid4().hex}"
        send_headers = {
            k: v for k, v in (headers or {}).items() if k.lower() not in _RESERVED_HEADERS
        }
        send_headers.update(
            {
                "Authorization": f"Bearer {bearer}",
                CLIENT_HEADER: CLIENT_NAME,
                REQUEST_ID_HEADER: request_id,
                "Accept": "application/json",
            }
        )
        try:
            response = await self._http.request(
                method, path, params=params, json=json, headers=send_headers
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # The request never left: nothing can have been applied.
            logger.warning("%s %s [%s]: %s", method, path, request_id, type(exc).__name__)
            raise DeskAPIUnavailableError(
                "unreachable", "DeskAPI is unreachable (connection failed).", request_id
            ) from None
        except httpx.TimeoutException:
            logger.warning("%s %s [%s]: timeout", method, path, request_id)
            raise DeskAPIUnavailableError(
                "timeout", "DeskAPI did not respond in time.", request_id
            ) from None
        except httpx.HTTPError as exc:
            # Read/write/protocol errors happen after (part of) the request was sent: DeskAPI
            # may have applied it.
            logger.warning("%s %s [%s]: %s", method, path, request_id, type(exc).__name__)
            raise DeskAPIUnavailableError(
                "interrupted", "The connection to DeskAPI broke during the request.", request_id
            ) from None

        return self._handle(response, request_id, method, path)

    @staticmethod
    def _handle(response: httpx.Response, request_id: str, method: str, path: str) -> Any:
        status = response.status_code
        body = _json_or_none(response)
        if 200 <= status < 300:
            if body is None and response.content:
                raise DeskAPIUnavailableError(
                    "bad_response", "DeskAPI returned an unreadable response.", request_id
                )
            return body

        rid = response.headers.get(REQUEST_ID_HEADER) or request_id
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict) and isinstance(err.get("code"), str):
            return_error = DeskAPIError(
                status=status,
                code=err["code"],
                message=_text_or_none(err.get("message")) or "DeskAPI reported an error.",
                hint=_text_or_none(err.get("hint")),
                details=err.get("details"),
                request_id=rid,
                retry_after=_parse_retry_after(response.headers.get("Retry-After")),
            )
            logger.info("%s %s [%s]: %s %s", method, path, rid, status, return_error.code)
            raise return_error
        logger.warning("%s %s [%s]: %s without error JSON", method, path, rid, status)
        if status >= 500:
            raise DeskAPIUnavailableError(
                "server_error", f"DeskAPI had an internal error (HTTP {status}).", rid
            )
        raise DeskAPIError(
            status=status,
            code="unexpected_response",
            message=f"DeskAPI returned an unexpected response (HTTP {status}).",
            request_id=rid,
            retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        )
