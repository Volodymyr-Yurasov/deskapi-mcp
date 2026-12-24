.PHONY: test test-integration lint fmt docker-build docker-up docker-down docker-logs tokens-add tokens-list

# Docker: the container runs as your uid:gid so it can read the 0600 registry it mounts.
MCP_TOKENS_DIR ?= ./.local/docker
COMPOSE = MCP_UID=$$(id -u) MCP_GID=$$(id -g) MCP_TOKENS_DIR=$(MCP_TOKENS_DIR) docker compose

test:
	uv run pytest

# Needs a running DeskAPI (make up in ../deskapi). See README "Integration tests".
test-integration:
	uv run pytest -m integration tests/integration

lint:
	uv run ruff check . && uv run ruff format --check .

fmt:
	uv run ruff check --fix . && uv run ruff format .

docker-build:
	$(COMPOSE) build

docker-up:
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
