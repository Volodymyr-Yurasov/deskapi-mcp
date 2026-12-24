.PHONY: test test-integration lint fmt docker-build docker-up docker-down docker-logs tokens-add tokens-list dev-http dev-http-down

# Docker: the container runs as your uid:gid so it can read the 0600 registry it mounts.
MCP_TOKENS_DIR ?= ./.local/docker
COMPOSE = MCP_UID=$$(id -u) MCP_GID=$$(id -g) MCP_TOKENS_DIR=$(MCP_TOKENS_DIR) docker compose

test:
	uv run pytest

# Needs a running DeskAPI (make up in ../deskapi). See README "Integration tests".
test-integration:
	MCP_IT_REQUIRED=1 uv run pytest -m integration tests/integration

lint:
	uv run ruff check . && uv run ruff format --check .

fmt:
	uv run ruff check --fix . && uv run ruff format .

docker-build:
	$(COMPOSE) build

docker-up:
	@test "$$(id -u)" != 0 -a "$${MCP_UID:-x}" != 0 || { echo "Refusing to run the container as root (uid 0): use your normal user." >&2; exit 1; }
	@test -f $(MCP_TOKENS_DIR)/mcp_tokens.json || { echo "No registry in $(MCP_TOKENS_DIR): run make tokens-add first." >&2; exit 1; }
	$(COMPOSE) up -d --build --wait

docker-down:
	$(COMPOSE) down

docker-logs:
	$(COMPOSE) logs -f deskapi-mcp

# make tokens-add NAME=ana@example.com DK_FILE=path/to/file-with-the-dk-token
# Runs on the host: verifies the dk_ token against DESKAPI_URL (default 127.0.0.1:8010),
# writes $(MCP_TOKENS_DIR)/mcp_tokens.json (0600, directory 0700, owned by you) and prints
# the new mcp_ token once.
tokens-add:
	@test -n "$(NAME)" -a -n "$(DK_FILE)" || { echo "usage: make tokens-add NAME=... DK_FILE=..." >&2; exit 2; }
	uv run deskapi-mcp tokens --file $(MCP_TOKENS_DIR)/mcp_tokens.json add --name "$(NAME)" --deskapi-token-file "$(DK_FILE)"

tokens-list:
	uv run deskapi-mcp tokens --file $(MCP_TOKENS_DIR)/mcp_tokens.json list

# Try the HTTP transport from Claude Code (README "Try HTTP from Claude Code"):
#   make dev-http ROLE=analyst [DOCKER=0]   issue a dev-<role> token from DeskAPI's seed
#                                            tokens, start the server, register deskapi-http
#                                            in Claude Code (local scope in ../deskapi)
#   make dev-http-down                       unregister, stop, revoke the dev-* tokens
# MCP_DEV_NAME, MCP_PORT, DESKAPI_TOKENS_FILE and DESKAPI_URL are read from the environment.
ROLE ?= support
DOCKER ?= 1

dev-http:
	uv run python scripts/dev_http.py up --role "$(ROLE)" --docker "$(DOCKER)"

dev-http-down:
	uv run python scripts/dev_http.py down
