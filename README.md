# deskapi-mcp

An MCP server that lets the support team, or an agent such as Claude Code, work with
[DeskAPI](../deskapi) **through its REST API only**. It never touches the database. It is
built on the official Python `mcp` SDK (2.4.x, `MCPServer`) and serves both stdio (local)
and Streamable HTTP (remote, Docker).

Every call acts as one DeskAPI user with that user's own token and role. DeskAPI stays the
real authority: roles, the 200 EUR support refund cap, idempotency, and the audit log
marked "via MCP". On top of that the server adds role-filtered lists, preview → confirm for
writes, a per-user refund rate limit, fencing of customer-written text, and compact
responses.

- Security model, layers, tests, and the limits of the server: [`docs/SECURITY.md`](docs/SECURITY.md)
- Response sizes in tokens, ours vs raw DeskAPI: [`docs/response-sizes.md`](docs/response-sizes.md)
- MCP Inspector screenshots and CLI outputs: [`docs/inspector/`](docs/inspector/README.md)
- Design and the decision log: [`docs/PLAN.md`](docs/PLAN.md)

## Architecture

```mermaid
flowchart LR
  subgraph Client["MCP client (Claude Code, Inspector)"]
    M["model"] --- CC["client + permission rules<br/>ask: refund_order, create_promo_code, resend_receipt"]
  end
  CC -- "stdio (DESKAPI_TOKEN in env)" --> S
  CC -- "Streamable HTTP, POST /mcp, Bearer mcp_…" --> G
  subgraph Server["deskapi-mcp"]
    G["HostOriginGate<br/>bad Host 421, bad Origin 403"] --> A["Bearer auth<br/>registry: sha256 of mcp_ → user's dk_"]
    A --> S["identity middleware<br/>one RequestIdentity per request"]
    S --> R["RoleFilter<br/>role from GET /me, cached 60 s"]
    R --> T["tools · resources · prompts"]
    T --> C["call() choke point, DeskAPIClient<br/>no cookies, no redirects<br/>X-DeskAPI-Client: mcp, X-Request-ID: mcp-…"]
    T -.-> U["untrusted.py fence + sanitise<br/>shaping.py compact JSON<br/>errors.py what / next"]
  end
  C -- "REST with the user's own dk_ token" --> D[("DeskAPI<br/>roles · limits · audit")]
```

Over HTTP the client's `mcp_` token is never forwarded. The server looks it up in its
registry and calls DeskAPI with the mapped user's own `dk_` token. Over stdio the process
acts as the `DESKAPI_TOKEN` user.

## What it exposes

### Tools (9)

| Tool | DeskAPI call | Roles | Kind |
|---|---|---|---|
| `whoami` | `GET /me` | all | read |
| `search_orders(email?, order_number?, status?, date_from?, date_to?, limit=20, cursor?)` | `GET /orders` | all | read, paginated (≤ 50, `next_cursor`) |
| `get_order(order_id)` | `GET /orders/{id}` + `/history` | all | read: items, payments, refunds, the last 20 history events; comment cut to 600 characters and fenced |
| `explain_price(order_id)` | `GET /orders/{id}/price-breakdown` | all | read: stored pricing steps with EUR strings |
| `list_reservations(status?, product_id?, limit=20, cursor?)` | `GET /reservations` | all | read, paginated |
| `get_sales_report(date_from, date_to)` | `GET /reports/sales` | analyst, manager | read: `by_day`, or `by_week` over 31 days |
| `resend_receipt(order_id)` | `POST /orders/{id}/receipt/resend` | support, manager | write, outward-facing (sends an e-mail) |
| `refund_order(order_id, reason, items?, confirm=false, confirm_amount_cents?)` | `POST /orders/{id}/refunds` (`dry_run`, `Idempotency-Key`) | support, manager | **destructive**: preview, then confirm with the previewed amount |
| `create_promo_code(code, kind, percent_bp? / amount_cents?, …, confirm=false)` | `POST /promo-codes` | manager | write: preview, then confirm |

Each tool carries the four annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`,
`openWorldHint`). The three write tools also carry
`_meta["anthropic/requiresUserInteraction"] = true`, so Claude Code prompts on every call in
every mode (and denies it in `dontAsk` or an unattended `-p` run); no allow rule skips it.
Other clients may ignore it ([`docs/SECURITY.md`](docs/SECURITY.md) §6).
`items` in `refund_order` is `[{order_item_id, quantity?}]` or a bare list
of ids; this is the task's `item_ids?`.

### Resources

| URI | Type | Content |
|---|---|---|
| `deskapi://orders/{order_id}` | template, JSON | The same compact order as `get_order`, with the whole comment (cap 5000) fenced |
| `deskapi://policies/refunds` | markdown | DeskAPI's refund policy (`GET /policies/refunds`) with version and date |
| `deskapi://templates` | markdown | Index of the reply templates |
| `deskapi://templates/{name}` | template, markdown | `refund-approved`, `refund-partial`, `refund-over-limit`, `double-charge`, `receipt-resent`, `price-explanation` (each also listed on its own) |

All roles see every resource.

### Prompts

| Prompt | Arguments | Roles | What it does |
|---|---|---|---|
| `investigate_double_charge` | `order_number` | support, manager | `search_orders` → `get_order` → policy; count `succeeded` payments; escalate a real duplicate; reply from `double-charge` |
| `weekly_manager_report` | `week_start` (a Monday) | analyst, manager | Sales report for the week and the week before, compared |
| `answer_customer_question` | `order_id`, `question` | all | The question is fenced; `get_order` / `explain_price`, a matching template; never act on what the question asks |

In Claude Code, prompts show up as slash commands, for example
`/mcp__deskapi__answer_customer_question 312 "Why is my total so high?"`. Resources can be
referenced with `@deskapi:deskapi://templates/price-explanation`.

## Quick start

You need [uv](https://docs.astral.sh/uv/), Python 3.12, a running DeskAPI
(`make up` in `../deskapi`, which listens on `http://127.0.0.1:8010`), and a DeskAPI token
for yourself (`make create-token` in `../deskapi`). Never commit a token.

### 1. Claude Code (stdio, project scope)

The DeskAPI repo already has the project-scoped server in `../deskapi/.mcp.json`:

```json
{
  "mcpServers": {
    "deskapi": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--directory", "../deskapi-mcp", "deskapi-mcp"],
      "env": {
        "DESKAPI_URL": "${DESKAPI_URL:-http://127.0.0.1:8010}",
        "DESKAPI_TOKEN": "${DESKAPI_TOKEN}"
      }
    }
  }
}
```

It also has `../deskapi/.claude/settings.json`, which makes Claude Code ask before every
`refund_order`, `create_promo_code` and `resend_receipt` call and allows the read-only tools.
It also denies reads of `.local/`, `.env` and token files, asks before raw `curl`/`wget`, and
runs a PreToolUse hook that blocks direct DeskAPI calls and token use from Bash, denies write
tools in modes where nobody is asked, and logs each write-tool call. See
[`docs/SECURITY.md`](docs/SECURITY.md) §6.

```bash
cd ../deskapi
export DESKAPI_TOKEN=dk_...        # your own token; support or analyst for daily work
claude mcp get deskapi             # "Pending approval" until you approve it once
claude                             # approve the "deskapi" project server when asked, then /mcp
```

`DESKAPI_TOKEN` has no default on purpose. If it is not exported, Claude Code passes the
text `${DESKAPI_TOKEN}` through unchanged, and the server stops with a clear error instead
of calling DeskAPI with it.

### 2. Streamable HTTP, local

```bash
uv run deskapi-mcp tokens add --name you@example.com --deskapi-token-file - <<<"$DESKAPI_TOKEN"
#   checks the dk_ token with GET /me, prints a new mcp_ token once (only its sha256 is stored)
uv run deskapi-mcp --transport http          # http://127.0.0.1:8765/mcp, GET /healthz
claude mcp add --transport http deskapi-http-manual http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer $MCP_TOKEN"   # local scope; never put it in .mcp.json
```

The HTTP mode is stateless with JSON responses. A missing, unknown or revoked bearer gets
401 with `WWW-Authenticate: Bearer`. An unlisted `Origin` gets 403 and an unlisted `Host`
gets 421, checked before auth on every path.

### 3. Docker

```bash
make tokens-add NAME=you@example.com DK_FILE=path/to/file-with-dk-token   # prints mcp_ once
make docker-up            # build, start, wait until healthy; http://127.0.0.1:8765/mcp
make docker-logs          # make docker-down stops it
```

The image runs the HTTP transport as a non-root user on a read-only root filesystem with
all capabilities dropped. Compose joins DeskAPI's network (`DESKAPI_NETWORK`, default
`deskapi_default`), calls `http://api:8000`, and publishes the port on `127.0.0.1` only.

The registry stays on the host in `MCP_TOKENS_DIR` (default `./.local/docker`) and is
bind-mounted read-only. The container runs as your uid:gid (the Makefile sets
`MCP_UID`/`MCP_GID` and refuses uid 0), because the server accepts only a 0600 registry
owned by its own user. `tokens add` and `tokens revoke` on the host apply in the running
container without a restart. With Docker Desktop they take about 0.1 s to arrive. Other
containers use `http://deskapi-mcp:8765/mcp`. Optional settings are in `.env.example`.

### 4. Try HTTP from Claude Code (one command)

```bash
make dev-http ROLE=analyst        # support (default), analyst or manager; DOCKER=0 = local process
#   ...open a new chat in ../deskapi; /mcp shows deskapi-http with http://127.0.0.1:8765/mcp
make dev-http-down                # unregister, stop, revoke the dev-* tokens
```

`make dev-http` (`scripts/dev_http.py`):

1. Reads the role's seed `dk_` token from `../deskapi/.local/tokens.json`
   (`DESKAPI_TOKENS_FILE`). It never prints it.
2. Undoes the previous run (see `dev-http-down` below), then issues `dev-<role>` with
   `deskapi-mcp tokens add --deskapi-token-file -`. The seed goes in on stdin. The new
   `mcp_` token stays in memory, and its id is read from the `Added token tok_…` line. The
   dev registry is `.local/dev-http/registry/` (git-ignored, 0700), its own `MCP_TOKENS_DIR`.
3. Starts the server.
   - With `DOCKER=1` it runs `docker-compose.dev.yml`, which is the same service extended
     under its own project and service name, `deskapi-mcp-dev`. Docker adds the service name
     as a DNS alias, so on DeskAPI's network the dev container is `deskapi-mcp-dev` and never
     `deskapi-mcp`. It builds its own image tag, `deskapi-mcp-dev:local`, so `make
     docker-up`'s `deskapi-mcp:local` is never retagged. It uses
     `MCP_NETWORK_ALIAS=deskapi-mcp-dev`, `MCP_TOKENS_DIR=.local/dev-http/registry`, your
     `MCP_UID`/`MCP_GID` and `MCP_HOST_PORT=$MCP_PORT`. It refuses to start while the
     `deskapi-mcp` project of `make docker-up` is running, and never stops that project.
   - With `DOCKER=0` it runs `deskapi-mcp --transport http` in the background, in its own
     process group, with the pid and log in `.local/dev-http/run/`.
   - `state.json` records what was started as soon as it starts. Signals are blocked
     between each step and the registration of its undo, so an interrupt cannot fall in
     between. The server child does not inherit the block.
   - It waits for `http://127.0.0.1:$MCP_PORT/healthz`. In local mode it then checks with
     `lsof` that our process group owns the listener.
   - It scans the server's output once for token-shaped values: `server.log` in local mode,
     `docker compose logs` after `--wait` in Docker mode. On a hit it fails and rolls back,
     and in local mode deletes the log. A `dk_` hit tells you to rotate the seed token.
4. Registers the server in Claude Code at local scope for the `../deskapi` folder, where
   local-scope entries are stored per project, as `deskapi-http` (`MCP_DEV_NAME`). The
   name must start with `deskapi-` or `deskapi_`, which is what the guard hook in
   `../deskapi` matches; anything else is refused. The name goes into `state.json` before
   Claude Code is touched.
   - The entry is `{"type": "http", "url": ..., "headersHelper": "cat
     <repo>/.local/dev-http/claude/deskapi-http.json"}`.
   - That file (0600) holds `{"Authorization": "Bearer mcp_..."}`, and Claude Code reads it
     at each connect.
   - If an entry of that name exists that `dev-http` did not create, it refuses. Remove that
     entry, pick another `MCP_DEV_NAME`, or run with `FORCE=1` to replace it.
   - `claude mcp get` does not show a `headersHelper`, so the script reads
     `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`) to tell entries apart. It only
     reads that file and prints nothing from it.
5. Prints the role, URL, server name and next steps, without the token.

Running it again with another role switches cleanly. A failure exits non-zero with a
message: DeskAPI down, no `../deskapi` folder or tokens file, unknown role,
`claude`/`docker`/`uv` missing, port busy, healthz timeout, a foreign listener, a token in
the log, or a failed `claude mcp add-json`. If it happens after the token is issued, the
rollback revokes the token, deletes the header file, stops what was started and removes
the entry. SIGINT, SIGTERM and SIGHUP roll back the same way, and further signals during
the rollback are ignored until it is done. A failed `docker compose logs` fails the run,
because the token check could not be made. A rollback step that fails
is reported, and `make dev-http-down` finishes it. `kill -9` cannot be caught: then run
`make dev-http-down`.

`make dev-http-down`:

- Removes the entry, but only one whose helper is our `cat <header file>`, so an entry
  you added by hand is left alone. A Claude config that cannot be read or has an
  unexpected shape counts as "not ours", and stop and revoke still run.
- Stops only the server recorded in `state.json`. For a local process it signals the
  process group only if the leader's start time and every member's command
  (`deskapi-mcp … --port <port>` from this repo) still match, so a reused pid is never
  signalled.
- Revokes every active `dev-*` token and deletes the header files.
- Runs each step even if another fails, reports the failures and exits non-zero.
  `state.json` keeps whatever is still to do, so the next run retries it.

It is safe to run when nothing is running.

The guard in `../deskapi` (hook and `ask` rules) covers the write tools of `deskapi-http`
and `deskapi-http-manual`. A custom `MCP_DEV_NAME` is not in the `ask` rules. The hook
still covers it (any `deskapi-<suffix>` or `deskapi_<suffix>`), and the server's
`requiresUserInteraction` flag forces a prompt under any name.

**How the token reaches Claude Code.** Never on a command line and never in
`~/.claude.json`. The JSON passed to `claude mcp add-json` names only the helper command.
The token sits in the 0600 header file in this repo's git-ignored `.local/`, which the
DeskAPI project's deny rules keep from Claude's file tools. `make dev-http-down` deletes the
file and revokes the token. We checked the alternatives:

- `--header "Authorization: Bearer …"` puts the token in the process arguments and in
  `~/.claude.json`.
- `claude mcp add-json <name> -` reads stdin, but it is refused inside a Claude Code session
  and still stores the token in `~/.claude.json`.
- A `${VAR}` header needs the variable in every later `claude` session.

The trade-off: Claude Code runs a `headersHelper` for a local-scope server only after you
accept the trust dialog for `../deskapi`. Until then it connects without the header, and the
server answers 401. The helper's absolute path is in your local Claude config, so if you move
this repo, run `make dev-http` again.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DESKAPI_URL` | `http://127.0.0.1:8010` | DeskAPI base URL (no userinfo, query or fragment; plain `http` to a non-loopback host only warns) |
| `DESKAPI_TOKEN` | required for stdio | `dk_` + 43 characters; a value starting with `${` is rejected; ignored over HTTP |
| `DESKAPI_CONNECT_TIMEOUT` | `3` | seconds |
| `DESKAPI_REQUEST_TIMEOUT` | `15` | seconds |
| `MCP_REFUND_RATE_LIMIT` | `5` | real refunds per DeskAPI user per rolling 10 minutes (in memory) |
| `MCP_HOST` | `127.0.0.1` | HTTP bind address (`--host`; IPv6 with or without brackets) |
| `MCP_PORT` | `8765` | HTTP port (`--port`) |
| `MCP_TOKENS_FILE` | `.local/mcp_tokens.json` | token registry (git-ignored; 0600, owned by the server's user, in a private directory) |
| `MCP_ALLOWED_ORIGINS` | none | extra allowed `Origin`s, comma-separated (`scheme://host[:port\|:*]`); loopback is always allowed |
| `MCP_ALLOWED_HOSTS` | none | extra allowed `Host` values (`host[:port\|:*]`, e.g. `deskapi-mcp:8765`); loopback is always allowed |

A config error exits with code 2 and a message on stderr that never contains the token.
Logs go to stderr (`--log-level`); stdout carries the protocol.

## Token CLI (HTTP mode)

```bash
uv run deskapi-mcp tokens add --name NAME --deskapi-token-file PATH|- [--no-verify]
uv run deskapi-mcp tokens list                       # id, name, created, revoked/disabled; no secrets
uv run deskapi-mcp tokens revoke --name NAME         # or --id tok_…; applies on the next request
uv run deskapi-mcp tokens --file other/registry.json list   # --file overrides MCP_TOKENS_FILE
```

`add` prints the new `mcp_` token once on stdout and nothing else. `revoke` keeps the entry
(id, name, hash, `revoked_at`) and blanks its DeskAPI token.

## Testing

```bash
make test                 # unit tests, offline (respx-mocked DeskAPI, in-memory MCP client)
make test-integration     # real DeskAPI + the real server over stdio and HTTP (about 15 s)
make lint                 # ruff check + format --check;  make fmt  fixes
```

The integration tests need a running DeskAPI (`DESKAPI_URL`) and its dev tokens
(`DESKAPI_TOKENS_FILE`, default `../deskapi/.local/tokens.json`). `make test-integration`
fails without them; a plain `uv run pytest -m integration` skips with the reason. The tests
create their own orders (`mcp-integration+<random>@example.test`), pay and refund them, and
check the audit row `source=mcp`. These orders stay in the dev database; seeded orders are
never changed.

**Docker mode:** run the same HTTP tests against the container:

```bash
make docker-up
MCP_URL=http://127.0.0.1:8765/mcp MCP_TOKENS_FILE=.local/docker/mcp_tokens.json make test-integration
```

The tests add their own tokens to that registry and revoke them at the end. The container
keeps its refund limit in memory, so several runs within 10 minutes can reach it. Raise the
limit with `MCP_REFUND_RATE_LIMIT=50 make docker-up`, or restart the container.

**Response sizes:** `uv run python scripts/measure_tokens.py --markdown` measures every
tool, resource and prompt against the raw DeskAPI JSON (see
[`docs/response-sizes.md`](docs/response-sizes.md)).
**Warning:** it writes to the dev DeskAPI database (3 orders, 3 refunds, 2 receipt resends
on its own synthetic orders); never run it against a real one.

## Verify with MCP Inspector

No LLM is needed. Run these from `../deskapi`, so the command is the same as in `.mcp.json`:

```bash
# CLI, stdio
npx @modelcontextprotocol/inspector --cli -e DESKAPI_TOKEN="$DESKAPI_TOKEN" \
  --method tools/list -- uv run --directory ../deskapi-mcp deskapi-mcp
npx @modelcontextprotocol/inspector --cli -e DESKAPI_TOKEN="$DESKAPI_TOKEN" \
  --method tools/call --tool-name get_order --tool-arg order_id=<id> \
  -- uv run --directory ../deskapi-mcp deskapi-mcp

# CLI, Streamable HTTP (server started as in Quick start 2)
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8765/mcp --transport http \
  --header "Authorization: Bearer $MCP_TOKEN" --method tools/list

# Web UI (http://127.0.0.1:6274): connect, then Tools / Resources / Prompts
npx @modelcontextprotocol/inspector -e DESKAPI_TOKEN="$DESKAPI_TOKEN" \
  --transport stdio uv run --directory ../deskapi-mcp deskapi-mcp
```

These were checked with Inspector 2.20.0. The screenshots and CLI outputs are in
[`docs/inspector/`](docs/inspector/README.md). Do not screenshot the UI's connection
settings while a real token is configured.

## Task requirements (part C) → where

| Requirement | Where |
|---|---|
| Works through DeskAPI's API, not the DB | `tools/_common.py` `make_call`, the one choke point; [Architecture](#architecture) |
| ≥ 8 tools: `search_orders` with pagination, `get_order`, `get_sales_report`, `resend_receipt`, `refund_order` (destructive), `list_reservations`, `create_promo_code`, `explain_price` | [Tools](#tools-9); `src/deskapi_mcp/tools/`; `tests/unit/test_read_tools.py`, `test_refund_tool.py`, `test_write_tools.py` |
| Resources `deskapi://orders/{id}`, `deskapi://policies/refunds`, reply templates | [Resources](#resources); `resources.py`, `templates/*.md` |
| ≥ 2 prompts (double charge, weekly report) | [Prompts](#prompts) (3); `prompts.py` |
| stdio and Streamable HTTP (in Docker) | [Quick start](#quick-start) 1–3; `cli.py`, `server.py`, `Dockerfile`, `docker-compose.yml` |
| HTTP auth: bearer mapped to a DeskAPI user and role | `auth.py` registry, [Token CLI](#token-cli-http-mode); SECURITY.md layers 9–10 |
| DeskAPI rights apply through MCP; analyst cannot `refund_order`, choice justified | SECURITY.md layers 1–2 and "Why hide AND refuse"; `test_roles_visibility.py`, integration `test_refund.py` |
| Destructive tools: annotations, confirm / dry run, limits (> 200 EUR needs a reason), audit "via MCP" | SECURITY.md layers 3–6 and 15; `tools/refunds.py`; integration `test_refund.py` (audit `source=mcp`) |
| Prompt injection: test that the server does not amplify it, and what cannot be solved server-side | SECURITY.md layer 7, §3, §5; `test_untrusted.py`, integration `test_injection.py` |
| Compact responses, pagination, sizes measured in tokens | [`docs/response-sizes.md`](docs/response-sizes.md), `scripts/measure_tokens.py` |
| Errors clear to the agent (what is wrong, what next), no stack trace | `errors.py`; `test_errors.py`; SECURITY.md layer 8 |
| Unit test per tool (mocked DeskAPI) + integration test with the real SDK client against a running server | [Testing](#testing); `tests/unit/`, `tests/integration/` |
| Checked in MCP Inspector (screenshots in `docs/`) | [`docs/inspector/`](docs/inspector/README.md) |
| Connected to Claude Code via `.mcp.json` in the DeskAPI repo (project scope) | `../deskapi/.mcp.json`, `../deskapi/.claude/settings.json`; [Quick start 1](#1-claude-code-stdio-project-scope) |
| OAuth (optional) | Not done (PLAN §5 C9) |

## Layout

```
src/deskapi_mcp/
  cli.py __main__.py     transports, `tokens` subcommand, logging
  config.py              settings and validation
  client.py              DeskAPI HTTP client (headers, timeouts, errors, no cookies/redirects)
  errors.py              DeskAPI code → "what went wrong, what next"
  untrusted.py           sanitise + nonce fence
  shaping.py             compact response builders, money formatting
  roles.py access.py     role matrix, identity + role filter middleware
  identity.py request_identity.py limits.py   /me cache, refund rate limit
  auth.py                MCP token registry, bearer verifier
  server.py              MCPServer, instructions, HTTP app, Host/Origin gate
  tools/ resources.py prompts.py templates/*.md
tests/unit/ tests/integration/ tests/fixtures/injections.json
scripts/measure_tokens.py scripts/export_injections.py scripts/dev_http.py (make dev-http)
docs/PLAN.md SECURITY.md response-sizes.{md,json} inspector/
```
