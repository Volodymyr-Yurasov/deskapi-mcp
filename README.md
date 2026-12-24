# deskapi-mcp

MCP server (official Python `mcp` SDK, 2.4.x) that lets support staff and agents work with
DeskAPI through its REST API only. Work in progress: see `docs/PLAN.md`.

## Run (stdio)

```bash
export DESKAPI_TOKEN=dk_...            # a DeskAPI API token (never commit it)
export DESKAPI_URL=http://127.0.0.1:8010   # optional, this is the default
uv run deskapi-mcp                     # same as: --transport stdio
```

| Variable | Default | Meaning |
|---|---|---|
| `DESKAPI_URL` | `http://127.0.0.1:8010` | DeskAPI base URL |
| `DESKAPI_TOKEN` | (required for stdio) | `dk_` + 43 characters; a value starting with `${` is rejected. Ignored over HTTP |
| `DESKAPI_CONNECT_TIMEOUT` | `3` | seconds |
| `DESKAPI_REQUEST_TIMEOUT` | `15` | seconds |
| `MCP_REFUND_RATE_LIMIT` | `5` | real refunds per DeskAPI user per 10 minutes |
| `MCP_HOST` | `127.0.0.1` | HTTP bind address (`--host`) |
| `MCP_PORT` | `8765` | HTTP port (`--port`) |
| `MCP_TOKENS_FILE` | `.local/mcp_tokens.json` | token registry (git-ignored, must be mode 0600) |
| `MCP_ALLOWED_ORIGINS` | (none) | extra allowed `Origin`s, comma-separated; loopback `http://localhost:*` etc. are always allowed |
| `MCP_ALLOWED_HOSTS` | (none) | extra allowed `Host` values (e.g. `deskapi-mcp:8765`); loopback always allowed |

Logs go to stderr; stdout carries the protocol. Tools, resources and prompts are listed
only for the DeskAPI role of the acting user (`GET /me`, cached 60 s).

## Run (Streamable HTTP)

Clients authenticate with tokens issued by this server (`mcp_...`), each mapped to one
DeskAPI user's own `dk_` token. The `mcp_` token is never sent to DeskAPI.

```bash
uv run deskapi-mcp tokens add --name alice@example.com --deskapi-token-file dk.txt
#   checks the dk_ token with GET /me (--no-verify skips), prints the new mcp_ token once
#   on stdout (only its sha256 is stored); "-" reads stdin
uv run deskapi-mcp tokens list                 # id, name, created, revoked (no tokens)
uv run deskapi-mcp tokens revoke --name alice@example.com   # or --id tok_...; immediate
uv run deskapi-mcp --transport http            # POST http://127.0.0.1:8765/mcp, GET /healthz
```

Stateless with JSON responses. Missing/unknown/revoked bearer → 401 with
`WWW-Authenticate: Bearer`; unlisted `Origin` → 403 and unlisted `Host` → 421, checked
before auth on every path. The registry must be 0600, owned by the server's user, in a
private directory.

## Docker

The image runs the Streamable HTTP transport (`ENTRYPOINT ["deskapi-mcp"]`, default
`--transport http`, `MCP_HOST=0.0.0.0`, port 8765, `HEALTHCHECK` on `/healthz`). Compose
joins DeskAPI's network (external, `DESKAPI_NETWORK`, default `deskapi_default`) and calls
`http://api:8000`; the port is published on `127.0.0.1:${MCP_HOST_PORT:-8765}` only.

```bash
make up                                     # in ../deskapi: DeskAPI must be running
make tokens-add NAME=ana@example.com DK_FILE=path/to/dk.txt   # prints the mcp_ token once
make docker-up                              # build, start, wait until healthy
make docker-logs                            # follow logs;  make docker-down  stops it
```

The registry lives on the host in `MCP_TOKENS_DIR` (default `./.local/docker`, git-ignored)
and is bind-mounted read-only; the container runs as your uid:gid (`MCP_UID`/`MCP_GID`, set
by the Makefile; `make docker-up` refuses uid 0) because the server only accepts a 0600
registry owned by its own user in a private directory (Docker secrets, mounted 0444, would be
refused). That mapping matters on Linux, where a bind mount keeps the host owner; Docker
Desktop maps ownership to the container user anyway, but there a registry change takes about
0.1 s to reach the container. Plain `docker compose up/down/logs` refuses to run without
`MCP_UID`/`MCP_GID`: use the make targets, or prefix `MCP_UID=$(id -u) MCP_GID=$(id -g)`.
Optional settings (`MCP_HOST_PORT`, `DESKAPI_NETWORK`, `MCP_ALLOWED_ORIGINS`,
`MCP_REFUND_RATE_LIMIT`) go in `.env` (see `.env.example`). `make tokens-add` /
`deskapi-mcp tokens revoke --file .local/docker/mcp_tokens.json ...` on the host take effect
in the running container without a restart. Other containers on the network use
`http://deskapi-mcp:8765/mcp` (allowed via `MCP_ALLOWED_HOSTS`). Hardening: read-only root
filesystem, `/tmp` tmpfs, all capabilities dropped, `no-new-privileges`, no secrets in the
image or the compose file.

## Integration tests

```bash
make test-integration     # real DeskAPI + real server over stdio and HTTP (about 15 s)
```

They need a running DeskAPI (`DESKAPI_URL`, default `http://127.0.0.1:8010`) and its dev
tokens (`DESKAPI_TOKENS_FILE`, default `../deskapi/.local/tokens.json`). Without them
`make test-integration` fails (it sets `MCP_IT_REQUIRED=1`); a plain
`uv run pytest -m integration` skips with the reason. `make test` excludes them (marker `integration`). They create their
own orders (`mcp-integration+<random>@example.test`, the cheapest product, quantity 1), pay
and refund them; these orders and their audit rows stay in the dev database. Seeded orders
are never changed.

Against the Docker container instead of a server started by the tests:

```bash
make docker-up
MCP_URL=http://127.0.0.1:8765/mcp MCP_TOKENS_FILE=.local/docker/mcp_tokens.json make test-integration
```

The tests add their own tokens to that registry and revoke them at the end (revoked
entries stay in the file, without their DeskAPI token). The stdio cases still start local
subprocesses. The refund limit (`MCP_REFUND_RATE_LIMIT`, default 5 real refunds per DeskAPI
user per 10 minutes) lives in the container's memory, so several runs within 10 minutes can
reach it. `make test-integration` then fails (it sets `MCP_IT_REQUIRED=1`); a plain
`uv run pytest -m integration` with `MCP_URL` skips those tests with the reason. Raise it for
test runs with `MCP_REFUND_RATE_LIMIT=50 make docker-up`, or restart the container. The
server the tests start themselves runs with a limit of 2, so a limiter that stops counting
per user makes the suite fail.

## Develop

```bash
make test   # unit tests, offline
make test-integration
make lint   # ruff check + format --check
make fmt
```
