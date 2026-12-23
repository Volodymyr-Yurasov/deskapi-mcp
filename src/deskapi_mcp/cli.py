"""Command line entry point: `deskapi-mcp [--transport stdio]`."""

import argparse
import logging
import sys
from collections.abc import Sequence

from deskapi_mcp.config import ConfigError, load_settings

TRANSPORTS = ("stdio",)  # step C6 adds "http"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="deskapi-mcp", description="MCP server for DeskAPI")
    parser.add_argument("--transport", choices=TRANSPORTS, default="stdio")
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    # stdout is the protocol channel on stdio: all logging goes to stderr.
    logging.basicConfig(
        stream=sys.stderr,
        level=args.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"deskapi-mcp: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None

    from deskapi_mcp.server import create_server

    server = create_server(settings)
    if args.transport == "stdio":
        server.run("stdio")
    else:  # pragma: no cover - guarded by argparse choices
        raise SystemExit(f"unsupported transport {args.transport!r}")
