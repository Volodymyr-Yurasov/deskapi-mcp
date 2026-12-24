"""Command line entry point.

    deskapi-mcp [--transport stdio]                      # DESKAPI_TOKEN from the environment
    deskapi-mcp --transport http [--host H] [--port P]   # MCP-issued bearer tokens
    deskapi-mcp tokens add --name NAME --deskapi-token-file PATH|- [--no-verify]
    deskapi-mcp tokens list
    deskapi-mcp tokens revoke (--id ID | --name NAME)

`tokens` works on `MCP_TOKENS_FILE` (or `--file`). `tokens add` prints the new `mcp_`
token once on stdout and nothing else there; everything else goes to stderr.
"""

import argparse
import asyncio
import ipaddress
import logging
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from deskapi_mcp.config import ConfigError, Settings, insecure_url_warning, load_settings

TRANSPORTS = ("stdio", "http")
logger = logging.getLogger("deskapi_mcp")


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number from 1 to 65535") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be a number from 1 to 65535")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskapi-mcp", description="MCP server for DeskAPI")
    parser.add_argument("--transport", choices=TRANSPORTS, default="stdio")
    parser.add_argument("--host", help="HTTP bind address (default MCP_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=_port, help="HTTP port (default MCP_PORT or 8765)")
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    sub = parser.add_subparsers(dest="command")
    tokens = sub.add_parser("tokens", help="manage MCP bearer tokens for the HTTP transport")
    tokens.add_argument("--file", help="registry path (default MCP_TOKENS_FILE)")
    actions = tokens.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="issue a token mapped to a DeskAPI token")
    add.add_argument("--name", required=True, help="a label, e.g. the person's e-mail")
    add.add_argument(
        "--deskapi-token-file",
        required=True,
        help="file holding the user's DeskAPI token (dk_...), or - for stdin",
    )
    add.add_argument(
        "--verify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="check the DeskAPI token with GET /me first (default; --no-verify skips it)",
    )
    actions.add_parser("list", help="list tokens (never shows token values)")
    revoke = actions.add_parser("revoke", help="revoke a token (takes effect at once)")
    which = revoke.add_mutually_exclusive_group(required=True)
    which.add_argument("--id")
    which.add_argument("--name")
    return parser


HEALTH_PATH = "/healthz"  # server.HEALTH_PATH (not imported: the server module is heavy)


class HealthzAccessFilter(logging.Filter):
    """Drops uvicorn access lines for `/healthz` (Docker probes it every 10 s); every other
    access line is kept."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            return args[2].split("?", 1)[0] != HEALTH_PATH
        return True


def configure_logging(level: str) -> None:
    # stdout is the protocol channel on stdio: all logging goes to stderr.
    logging.basicConfig(
        stream=sys.stderr,
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Their INFO lines carry full URLs, including query strings (customer emails).
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, HealthzAccessFilter) for f in access.filters):
        access.addFilter(HealthzAccessFilter())


def _fail(message: str, code: int = 2) -> SystemExit:
    print(f"deskapi-mcp: {message}", file=sys.stderr)
    return SystemExit(code)


def _settings(transport: str, args: argparse.Namespace) -> Settings:
    env = dict(os.environ)
    if getattr(args, "host", None):
        env["MCP_HOST"] = args.host
    if getattr(args, "port", None):
        env["MCP_PORT"] = str(args.port)
    if getattr(args, "file", None):
        env["MCP_TOKENS_FILE"] = args.file
    try:
        return load_settings(env, transport=transport)  # type: ignore[arg-type]
    except ConfigError as exc:
        raise _fail(f"configuration error: {exc}") from None


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    configure_logging(args.log_level)
    if args.command == "tokens":
        tokens_main(args)
        return
    transport = args.transport
    if transport == "stdio" and (args.host or args.port):
        raise _fail("--host and --port apply only to --transport http")
    settings = _settings(transport, args)

    warning = insecure_url_warning(settings)
    if warning:
        logger.warning(warning)

    if transport == "stdio":
        from deskapi_mcp.server import create_server

        create_server(settings).run("stdio")
    else:
        run_http(settings)


def run_http(settings: Settings) -> None:
    import uvicorn

    from deskapi_mcp.auth import RegistryError, RegistryTokenVerifier, TokenRegistry
    from deskapi_mcp.server import create_server, http_app

    try:
        registry = TokenRegistry(settings.mcp_tokens_file)
    except RegistryError as exc:
        raise _fail(f"configuration error: {exc}") from None
    if registry.active_count() == 0:
        logger.warning("MCP_TOKENS_FILE has no active token: every request will get 401.")
    if not _is_loopback(settings.mcp_host):
        logger.warning(
            "Binding to %s (not loopback). Only Host values in MCP_ALLOWED_HOSTS (and "
            "loopback) are accepted; put TLS in front of it.",
            settings.mcp_host,
        )
    server = create_server(
        settings, transport="http", token_verifier=RegistryTokenVerifier(registry)
    )
    app = http_app(server, settings)
    uvicorn.run(
        app,
        host=settings.mcp_host,  # IPv6 without brackets, as uvicorn binds it
        port=settings.mcp_port,
        log_config=None,
        server_header=False,
        proxy_headers=False,
    )


# --- tokens ----------------------------------------------------------------------------------


def _read_deskapi_token(source: str) -> str:
    try:
        raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _fail(f"cannot read the DeskAPI token file ({type(exc).__name__})") from None
    return raw.strip()


async def _verify_deskapi_token(settings: Settings, token: str) -> str:
    from deskapi_mcp.client import DeskAPIClient, DeskAPIError, DeskAPIUnavailableError

    try:
        async with DeskAPIClient(settings) as client:
            me = await client.get("/api/v1/me", token=token)
    except DeskAPIError as exc:
        raise _fail(f"DeskAPI refused the token (HTTP {exc.status}, {exc.code}).", 1) from None
    except DeskAPIUnavailableError as exc:
        raise _fail(f"could not verify the token: {exc}", 1) from None
    if not isinstance(me, dict):
        raise _fail("DeskAPI returned an unexpected /me response.", 1)
    return f"DeskAPI user id {me.get('id')}, role {me.get('role')}"


def tokens_main(args: argparse.Namespace) -> None:
    from deskapi_mcp.auth import RegistryError, add_token, read_registry, revoke_token
    from deskapi_mcp.config import TOKEN_RE

    settings = _settings("http", args)
    path = Path(settings.mcp_tokens_file)
    try:
        if args.action == "add":
            dk = _read_deskapi_token(args.deskapi_token_file)
            if not TOKEN_RE.fullmatch(dk):
                raise _fail(
                    "the DeskAPI token has the wrong format: expected 'dk_' + 43 characters"
                )
            if args.verify:
                print(
                    f"Verified: {asyncio.run(_verify_deskapi_token(settings, dk))}.",
                    file=sys.stderr,
                )
            entry, token = add_token(path, args.name, dk)
            print(
                f"Added token {entry.id} ({entry.name}) to {path}. It is shown once, below; "
                "store it now (only its hash is kept).",
                file=sys.stderr,
            )
            print(token)
        elif args.action == "list":
            entries = read_registry(path)
            print(f"{'id':<16} {'name':<32} {'created':<20} status")
            for e in entries:
                if e.revoked_at:
                    status = f"revoked {e.revoked_at}"
                else:
                    status = "active" if e.active else "disabled (no DeskAPI token)"
                print(f"{e.id:<16} {e.name:<32} {e.created_at:<20} {status}")
        else:
            entry = revoke_token(path, token_id=args.id, name=args.name)
            print(f"Revoked {entry.id} ({entry.name}) at {entry.revoked_at}.")
    except RegistryError as exc:
        raise _fail(str(exc)) from None
