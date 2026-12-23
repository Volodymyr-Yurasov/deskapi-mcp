"""Command line entry point: `deskapi-mcp [--transport stdio]`."""

import argparse
import logging
import sys
from collections.abc import Sequence

from deskapi_mcp.config import ConfigError, insecure_url_warning, load_settings

TRANSPORTS = ("stdio",)  # step C6 adds "http"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskapi-mcp", description="MCP server for DeskAPI")
    parser.add_argument("--transport", choices=TRANSPORTS, default="stdio")
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    return parser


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


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    configure_logging(args.log_level)
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"deskapi-mcp: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None

    warning = insecure_url_warning(settings)
    if warning:
        logging.getLogger("deskapi_mcp").warning(warning)

    from deskapi_mcp.server import create_server

    server = create_server(settings)
    if args.transport == "stdio":
        server.run("stdio")
    else:  # pragma: no cover - guarded by argparse choices
        raise SystemExit(f"unsupported transport {args.transport!r}")
