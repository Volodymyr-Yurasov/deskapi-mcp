"""Settings from the environment, validated at startup.

The token is a `SecretStr`; error messages are built from our own text only, never from
pydantic's default output (which would echo the offending input value).
"""

import ipaddress
import os
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx
from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

TOKEN_RE = re.compile(r"dk_[A-Za-z0-9_-]{43}")
DEFAULT_URL = "http://127.0.0.1:8010"


class ConfigError(Exception):
    """Invalid or missing configuration. The message is safe to print."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(populate_by_name=True, extra="ignore")

    deskapi_url: str = Field(DEFAULT_URL, validation_alias="DESKAPI_URL")
    deskapi_token: SecretStr = Field(SecretStr(""), validation_alias="DESKAPI_TOKEN")
    connect_timeout: float = Field(
        3.0, gt=0, allow_inf_nan=False, validation_alias="DESKAPI_CONNECT_TIMEOUT"
    )
    request_timeout: float = Field(
        15.0, gt=0, allow_inf_nan=False, validation_alias="DESKAPI_REQUEST_TIMEOUT"
    )
    # Real (non-dry-run, non-replay) refunds per DeskAPI user per rolling 10 minutes.
    refund_rate_limit: int = Field(5, ge=1, le=1000, validation_alias="MCP_REFUND_RATE_LIMIT")

    @field_validator("deskapi_url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        msg = "DESKAPI_URL must be an http(s) URL such as http://127.0.0.1:8010"
        if re.search(r"[\s\x00-\x1f\x7f]", v):
            raise ValueError(msg)
        try:
            httpx.URL(v)
            parts = urlsplit(v)
            host = parts.hostname
            parts.port  # noqa: B018 - raises ValueError on a bad port
        except (ValueError, httpx.InvalidURL):
            raise ValueError(msg) from None
        if parts.scheme not in ("http", "https") or not host:
            raise ValueError(msg)
        if parts.username is not None or parts.password is not None:
            raise ValueError("DESKAPI_URL must not contain credentials (user:password@).")
        if parts.query or parts.fragment:
            raise ValueError("DESKAPI_URL must not contain a query string or fragment.")
        return v

    @field_validator("deskapi_token", mode="after")
    @classmethod
    def _check_token(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value().strip()
        if not raw:
            raise ValueError(
                "DESKAPI_TOKEN is not set. Export a DeskAPI API token (dk_...) before starting."
            )
        if raw.startswith("${"):
            raise ValueError(
                "DESKAPI_TOKEN contains an unexpanded variable (starts with '${'). "
                "The client did not substitute it: export DESKAPI_TOKEN in the shell that "
                "launches the client."
            )
        if not TOKEN_RE.fullmatch(raw):
            raise ValueError("DESKAPI_TOKEN has the wrong format: expected 'dk_' + 43 characters.")
        return SecretStr(raw)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build `Settings` from `environ` (default: `os.environ`), or raise `ConfigError`."""
    env = os.environ if environ is None else environ
    values = {k: v for k, v in env.items() if k.startswith(("DESKAPI_", "MCP_"))}
    try:
        return Settings.model_validate(values)
    except ValidationError as exc:
        messages = []
        for err in exc.errors(include_input=False, include_url=False, include_context=False):
            msg = str(err["msg"]).removeprefix("Value error, ")
            field = ".".join(str(p) for p in err["loc"])
            messages.append(msg if msg.startswith(("DESKAPI_", "MCP_")) else f"{field}: {msg}")
        raise ConfigError("; ".join(messages)) from None


def insecure_url_warning(settings: Settings) -> str | None:
    """A warning text if the token would travel over plain http to a non-loopback host."""
    parts = urlsplit(settings.deskapi_url)
    host = (parts.hostname or "").lower()
    try:
        loopback = ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parts.scheme == "http" and not loopback:
        return "DESKAPI_URL uses plain http to a non-loopback host: the token is sent unencrypted."
    return None
