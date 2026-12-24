# deskapi-mcp: Streamable HTTP MCP server for DeskAPI.
# Build: make docker-build   Run: make docker-up (see docker-compose.yml and README).

FROM python:3.12-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.17 /uv /bin/

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /src
# Dependencies first (cached layer), then the project itself; never the dev group.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable


FROM python:3.12-slim

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8765 \
    MCP_TOKENS_FILE=/run/deskapi-mcp/tokens/mcp_tokens.json

# Non-root default user. Compose overrides it with the host uid:gid so that the
# bind-mounted token registry (0600) belongs to the server's effective uid.
RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin mcp

COPY --from=build /opt/venv /opt/venv

USER 10001:10001
WORKDIR /tmp
EXPOSE 8765

# Liveness only (no auth, no DeskAPI call). Host 127.0.0.1 is always allowed.
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('MCP_PORT', '8765')}/healthz\", timeout=2)"]

ENTRYPOINT ["deskapi-mcp"]
CMD ["--transport", "http"]
