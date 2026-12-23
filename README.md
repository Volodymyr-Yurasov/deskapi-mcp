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

## Develop

```bash
make test   # pytest
make lint   # ruff check + format --check
make fmt
```
