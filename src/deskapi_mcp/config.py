"""Settings from the environment, validated at startup.

The token is a `SecretStr`; error messages are built from our own text only, never from
pydantic's default output (which would echo the offending input value).
"""

import ipaddress
import os
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

TOKEN_RE = re.compile(r"dk_[A-Za-z0-9_-]{43}")
DEFAULT_URL = "http://127.0.0.1:8010"
DEFAULT_TOKENS_FILE = ".local/mcp_tokens.json"  # git-ignored
Transport = Literal["stdio", "http"]

_HOST_PART = r"(?:\[[0-9a-f:.]+\]|[a-z0-9.-]+)"
_PORT_PART = r"(?::(?:[0-9]{1,5}|\*))?"
_ORIGIN_RE = re.compile(rf"https?://{_HOST_PART}{_PORT_PART}", re.ASCII)
_HOST_RE = re.compile(rf"{_HOST_PART}{_PORT_PART}", re.ASCII)
_BIND_RE = re.compile(r"[A-Za-z0-9.:-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\]", re.ASCII)


def _split_list(value: Any) -> Any:
    if isinstance(value, str):
        return tuple(part.strip().lower() for part in value.split(",") if part.strip())
    return value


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
    # Set by `load_settings(transport=...)` from the CLI flag, not by the user.
    transport: Transport = Field("stdio", validation_alias="MCP_TRANSPORT")
    # Streamable HTTP transport (C6). DESKAPI_TOKEN is not used there: every request carries
    # the mapped user's own DeskAPI token from the registry.
    mcp_host: str = Field("127.0.0.1", validation_alias="MCP_HOST")
    mcp_port: int = Field(8765, ge=1, le=65535, validation_alias="MCP_PORT")
    mcp_tokens_file: str = Field(DEFAULT_TOKENS_FILE, validation_alias="MCP_TOKENS_FILE")
    # Added to the loopback defaults (http://localhost:*, http://127.0.0.1:*, http://[::1]:*).
    # NoDecode: the env source must hand the raw comma-separated string to the validator
    # (by default it JSON-decodes tuple fields, so `a,b` or an empty value failed).
    mcp_allowed_origins: Annotated[tuple[str, ...], NoDecode] = Field(
        (), validation_alias="MCP_ALLOWED_ORIGINS"
    )
    # Added to the loopback Host defaults (localhost:*, 127.0.0.1:*, [::1]:*).
    mcp_allowed_hosts: Annotated[tuple[str, ...], NoDecode] = Field(
        (), validation_alias="MCP_ALLOWED_HOSTS"
    )

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, *_sources, **_kw):
        """Only the values given to the constructor: `load_settings(environ)` decides what
        is read (the CLI passes `os.environ`), so nothing else in the process environment,
        a dotenv file or secrets dir can slip in behind the mapping."""
        return (init_settings,)

    @field_validator("mcp_host")
    @classmethod
    def _check_host(cls, v: str) -> str:
        v = v.strip()
        msg = "MCP_HOST must be a host name or IP address such as 127.0.0.1 or ::1"
        if not _BIND_RE.fullmatch(v):
            raise ValueError(msg)
        bare = v[1:-1] if v.startswith("[") else v
        if ":" in bare:  # IPv6: stored without brackets, the form uvicorn binds
            try:
                ipaddress.IPv6Address(bare)
            except ValueError:
                raise ValueError(msg) from None
        elif v.startswith("["):
            raise ValueError(msg)
        return bare

    @property
    def mcp_host_for_url(self) -> str:
        """`mcp_host` as it appears in a URL (IPv6 in brackets)."""
        return f"[{self.mcp_host}]" if ":" in self.mcp_host else self.mcp_host

    @field_validator("mcp_tokens_file")
    @classmethod
    def _check_tokens_file(cls, v: str) -> str:
        v = v.strip()
        if not v or "\x00" in v:
            raise ValueError("MCP_TOKENS_FILE must be a file path")
        return v

    @field_validator("mcp_allowed_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: Any) -> Any:
        values = _split_list(v)
        for item in values:
            if not isinstance(item, str) or not _ORIGIN_RE.fullmatch(item):
                raise ValueError(
                    "MCP_ALLOWED_ORIGINS must be a comma-separated list of origins such as "
                    "https://app.example.com or http://localhost:* (scheme://host[:port|:*], "
                    "no path)"
                )
        return values

    @field_validator("mcp_allowed_hosts", mode="before")
    @classmethod
    def _split_hosts(cls, v: Any) -> Any:
        values = _split_list(v)
        for item in values:
            if not isinstance(item, str) or not _HOST_RE.fullmatch(item):
                raise ValueError(
                    "MCP_ALLOWED_HOSTS must be a comma-separated list of Host values such as "
                    "deskapi-mcp:8765 or mcp.example.com:* (host[:port|:*])"
                )
        return values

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
            return SecretStr("")  # required for stdio: checked in `_require_token`
        if raw.startswith("${"):
            raise ValueError(
                "DESKAPI_TOKEN contains an unexpanded variable (starts with '${'). "
                "The client did not substitute it: export DESKAPI_TOKEN in the shell that "
                "launches the client."
            )
        if not TOKEN_RE.fullmatch(raw):
            raise ValueError("DESKAPI_TOKEN has the wrong format: expected 'dk_' + 43 characters.")
        return SecretStr(raw)

    @model_validator(mode="after")
    def _require_token(self) -> "Settings":
        if self.transport == "http":
            # Never used over HTTP (no fallback to an operator token): always empty.
            self.deskapi_token = SecretStr("")
        elif not self.deskapi_token.get_secret_value():
            raise ValueError(
                "DESKAPI_TOKEN is not set. Export a DeskAPI API token (dk_...) before starting."
            )
        return self


def load_settings(
    environ: Mapping[str, str] | None = None, *, transport: Transport = "stdio"
) -> Settings:
    """Build `Settings` from `environ` (default: `os.environ`), or raise `ConfigError`.

    With `transport="http"` (also used by `deskapi-mcp tokens`) `DESKAPI_TOKEN` is not
    required and is dropped: each HTTP request uses its mapped user's own DeskAPI token."""
    env = os.environ if environ is None else environ
    values = {k: v for k, v in env.items() if k.startswith(("DESKAPI_", "MCP_"))}
    if transport == "http":
        values.pop("DESKAPI_TOKEN", None)
    values["MCP_TRANSPORT"] = transport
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
