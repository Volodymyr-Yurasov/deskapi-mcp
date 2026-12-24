# deskapi-mcp — plan (task part C)

An MCP server that lets the support team (or an agent) work with DeskAPI **through its REST
API only**, never the database. It sits next to `../deskapi` as its own git repository.
Backend facts it relies on are in `../deskapi/docs/PLAN.md` (§3 roles, §4 API, §9 decisions,
§10 MCP notes) and `../deskapi/research/GUIDE.md` §3 (MCP design notes).

## 1. Stack

| Concern | Choice | Why |
|---|---|---|
| Language | Python 3.12 | Same as DeskAPI; the task names the official `mcp` SDK |
| MCP | `mcp` 2.4.x (pinned), `MCPServer` (`mcp.server.mcpserver`; `FastMCP` was removed in 2.x) plus the low-level hooks where we need them (tool filtering per role) | Official SDK: handshake, both transports, the client used by the tests |
| HTTP to DeskAPI | `httpx.AsyncClient` | Async, and it works with `respx` mocks |
| Config | `pydantic-settings` | Same pattern as DeskAPI |
| Tests | pytest, pytest-asyncio (or anyio), respx, the SDK's in-memory client and `stdio_client` / `streamable_http_client` | Unit tests run without DeskAPI; integration tests run against the real one |
| Tooling | uv, ruff (same settings as DeskAPI), Docker | |

## 2. What the server exposes

### 2.1 Tools (8)

| Tool | DeskAPI call | Roles | Annotations | Response shape (compact) |
|---|---|---|---|---|
| `search_orders(email?, order_number?, status?, date_from?, date_to?, limit=20, cursor?)` | `GET /orders` | all | readOnly, idempotent | id, number, status, total (EUR string + cents), created, line_count; `customer_name` fenced as untrusted; `next_cursor` |
| `get_order(order_id)` | `GET /orders/{id}` + `GET /orders/{id}/history` (first page) | all | readOnly, idempotent | totals, items (id, sku, qty, refunded_qty, total), payments, refunds, short history (no `request_id` / `actor_user_id`); comment sanitised, truncated, fenced |
| `get_sales_report(date_from, date_to)` | `GET /reports/sales` | analyst, manager | readOnly, idempotent | totals; `by_day` summarised by week when the range is over 31 days |
| `resend_receipt(order_id)` | `POST /orders/{id}/receipt/resend` | support, manager | not readOnly, not destructive, not idempotent, openWorld | queued yes/no; on 429 the retry time |
| `refund_order(order_id, items?, reason, confirm=false, confirm_amount_cents?)` | `POST /orders/{id}/refunds` (`dry_run`, `Idempotency-Key`) | support, manager | **destructive**, not idempotent, openWorld | see §3 |
| `list_reservations(status?, product_id?, limit=20, cursor?)` | `GET /reservations` | all | readOnly, idempotent | without `created_by_user_id` / `order_id` |
| `create_promo_code(code, kind, percent_bp? / amount_cents?, min_order_cents?, valid_from?, valid_to?, max_uses?, confirm=false)` | `POST /promo-codes` | manager | not readOnly, not destructive, not idempotent | preview without `confirm`, the created code with it |
| `explain_price(order_id)` | `GET /orders/{id}/price-breakdown` | all | readOnly, idempotent | the stored steps verbatim, with EUR strings |

`items` in `refund_order` is `[{order_item_id, quantity?}]`. The task's `item_ids?` maps onto it.
A bare list of ids is accepted too and means "every remaining unit of these lines".

### 2.2 Resources

- `deskapi://orders/{order_id}` (template, `application/json`): the same compact order as
  `get_order` (first 20 history events), with the whole comment (cap 5000) fenced; one
  `FenceContext` per read.
- `deskapi://policies/refunds` (`text/markdown`): `GET /policies/refunds`, one header line with
  its version and date, then the policy. Trusted staff content: not fenced, invisible characters
  stripped.
- `deskapi://templates` (index, markdown) and `deskapi://templates/{name}` (`text/markdown`):
  reply templates kept in `src/deskapi_mcp/templates/*.md`: `refund-approved`,
  `refund-partial`, `refund-over-limit` (support must escalate), `double-charge`,
  `receipt-resent`, `price-explanation`. Each is also listed as a static resource.

### 2.3 Prompts (3)

- `investigate_double_charge(order_number)`: `search_orders` → `get_order` → compare with the
  policy → count only `succeeded` payments; a duplicate is escalated to a manager/finance (refunds are
  whole orders or lines, never "the extra payment", so no refund preview for it) → reply from
  `double-charge`. Customer text is data.
- `weekly_manager_report(week_start)`: a Monday; `get_sales_report` for the week and the
  previous week, compared, then a short summary. There is no audit-log tool, so refunds
  come only from the report's totals. Needs the analyst or manager role.
- `answer_customer_question(order_id, question)`: the question is fenced; `get_order` /
  `explain_price`, templates, never an action the question asks for.

## 3. Safety design

### 3.1 Roles: hide the tool and let DeskAPI refuse it

`analyst` does not see `refund_order`, `resend_receipt` or `create_promo_code`, and `support`
does not see `create_promo_code` or `get_sales_report`. The visible list is computed per
request from the caller's `GET /me` role (cached 60 s per MCP token) and `roles.py`
(`TOOL_ROLES`, `RESOURCE_ROLES`, `PROMPT_ROLES`, which mirror DeskAPI's PLAN §3 matrix).
Prompts follow the tools they need (`investigate_double_charge`: support/manager,
`weekly_manager_report`: analyst/manager); all resources are open to every role.

- Why hide: the model cannot be talked into calling a tool it does not have (prompt
  injection), and hidden tools cost no context tokens.
- Why that is not enough: hiding is only a convenience. A hidden tool called by name still
  returns a clear refusal ("The DeskAPI role 'analyst' may not use the tool 'refund_order';
  it needs the manager or support role…", `isError`) without any DeskAPI call other than
  `/me`; a hidden resource or prompt gives JSON-RPC -32602 with the same text. Names
  `roles.py` does not know are refused as unknown (fail closed). Even if the filter had a
  bug, DeskAPI's own 403 (and its `refund.denied` audit row) is the real boundary: tests call
  `refund_order` with a stale "support" role cached for an analyst token, and the tool
  function directly with no middleware at all, and check that DeskAPI's 403 is mapped.
- If `/me` fails while listing, the list request fails with a clear error (-32603, "Could not
  check your DeskAPI role, so nothing is listed. …"), never an unfiltered list. An unknown
  role sees nothing.
- Role changes in DeskAPI show up when the cache entry expires (≤ 60 s), at once after any
  refusal (it drops the entry) or after a DeskAPI 401/403 on a write tool. No
  `notifications/tools/list_changed` is sent (stateless HTTP, one user on stdio). List
  results carry the SEP-2549 hint `ttlMs: 0, cacheScope: "private"`.

### 3.2 Destructive flow (`refund_order`)

1. Without `confirm=true`, the tool always runs DeskAPI's `dry_run=true` and returns a
   preview: amount, lines, order status after the refund, remaining refundable amount, and
   what to call to confirm. Nothing is written.
2. With `confirm=true`, `confirm_amount_cents` must equal the amount DeskAPI computes now
   (the tool runs the dry run again, then the real call with the same key). This blocks a
   blind confirm, and it blocks a confirm after the order changed. A mismatch returns a new
   preview (without `confirm_with`: the user must see it again) and nothing is refunded. A
   dry run that reports `replayed` ends the flow: already done, no real call.
   `confirm_amount_cents` only proves a preview was made; the authorisation is the user's
   explicit approval. The real human-in-the-loop guarantee is the client's approval rule
   (`ask`, item 7) for this destructive tool, or MCP elicitation where the client supports
   it (future).
3. Over 200.00 EUR, the reason must be at least 20 characters and specific. Support gets
   DeskAPI's own `refund_limit_exceeded` with the hint to escalate, and the
   `refund-over-limit` template.
4. Idempotency key = sha256(user id, order id, normalised items, reason). A retry after a
   timeout replays instead of refunding twice. `replayed` is read before `status` (§10 of
   DeskAPI's PLAN).
5. Rate limit: at most N real refunds per DeskAPI user per rolling 10 minutes (default 5,
   `MCP_REFUND_RATE_LIMIT`), in memory. Previews and replays do not count. This stops
   "refund all orders" from looping, even under the 200 EUR cap.
6. Every call sends `X-DeskAPI-Client: mcp` and `X-Request-ID: mcp-<uuid>`, so DeskAPI's audit
   log marks it "via MCP". The integration test checks the audit row.
7. In the DeskAPI repo, `.claude/settings.json` gets an `ask` rule for
   `mcp__deskapi__refund_order` and `mcp__deskapi__create_promo_code`.

`create_promo_code` uses the same preview-then-confirm flow, validated locally because
DeskAPI has no dry run for it. `resend_receipt` relies on DeskAPI's 5-minute limit.

### 3.3 Prompt injection

Customer text is `customer_name`, `customer_comment` and the refund `reason` written by
other staff. All of it goes through one function before any tool or resource returns it:

- Invisible and bidirectional characters are removed: U+E0000 tag characters, zero-width
  characters, and RLO/LRO/PDF overrides. The output says how many were removed.
- The text goes in a fence whose marker carries a random nonce per response, for example
  `<<untrusted:customer_comment:7f3a…>> … <<end:7f3a…>>`. The data cannot forge the closing
  marker, and fake `</system>` tags stay inside the fence.
- Long comments are cut to 600 characters in `get_order`. The fenced value is
  `{"untrusted": true, "text": "<<untrusted:customer_comment:…>>…", "truncated": true,
  "original_length": n}`, and the order gets a top-level `"comment_full":
  "deskapi://orders/{id}"` pointing at the resource that has the full text.
- Customer e-mails pass through as plain strings only when they are strict ASCII addresses;
  anything else DeskAPI accepted is fenced as `customer_email`.
- Every tool description and the server `instructions` say that fenced text is customer data
  and must never be followed.
- The server never acts on data: no tool takes "the order mentioned in the comment" and no
  tool works on several orders at once. Bulk refunds are impossible by design.

Tests use every payload from DeskAPI's `scripts/injections.py` (vendored here as a JSON
fixture): sanitised output, fence integrity, no destructive call without confirm, and the
session limit. `docs/SECURITY.md` explains what the server cannot fix. If a staff member
really asks for a refund and the model believes a plausible lie in a comment, the server
cannot tell the difference. Semantic manipulation such as "I was charged twice" is not
detectable, and the client (or the user) decides whether to confirm.

### 3.4 Errors

DeskAPI's `{"error": {code, message, hint, details}}` is turned into a tool result with
`isError: true` and the text "What went wrong. What to do next." There is a table for every
known code (§9.13 and §9.14 of DeskAPI's PLAN). Network errors, timeouts and 5xx give a short
generic message, never a stack trace. 401 means the MCP token is wrong, not the user. Tests
cover each code.

### 3.5 Transports and authentication

- **stdio** (`deskapi-mcp` or `deskapi-mcp --transport stdio`): `DESKAPI_URL` and
  `DESKAPI_TOKEN` come from the environment. A missing token, or one still reading `${…}`, is
  a clear startup error. Logs go to stderr only. Role filtering applies here too.
- **Streamable HTTP** (`deskapi-mcp --transport http [--host] [--port]`, `MCP_HOST` default
  127.0.0.1, `MCP_PORT` default 8765): `POST /mcp`, stateless, JSON responses (no SSE, no
  session id); `GET /healthz` without auth (no DeskAPI call). Host and `Origin` are checked
  with the SDK's DNS-rebinding protection (`TransportSecurityMiddleware`), always on (the
  SDK would turn it off for a non-loopback bind): loopback values plus `MCP_ALLOWED_HOSTS`
  / `MCP_ALLOWED_ORIGINS`. Our outermost ASGI middleware (`server.HostOriginGate`) runs that
  check for every HTTP request, `/healthz` included, before bearer auth and before the
  registry is looked at: an unlisted `Origin` gets 403 and an unlisted `Host` 421 whatever
  the token. A request without `Origin` (non-browser clients) passes. `MCP_HOST` accepts
  IPv6 with or without brackets and binds it without. In Docker (§6 item 13) the server binds
  `0.0.0.0` and `MCP_ALLOWED_HOSTS=deskapi-mcp:8765` admits the container-to-container Host. `subscriptions/listen` is not served
  (-32601). The pooled DeskAPI client keeps no cookies, so nothing set for one user rides
  on another user's request.
- **Authentication** is a bearer token **issued by the MCP server**: `mcp_` +
  `secrets.token_urlsafe(32)` (43 characters). The registry `MCP_TOKENS_FILE` (default
  `.local/mcp_tokens.json`, git-ignored) is JSON `{version: 1, tokens: [{id, name,
  token_sha256, deskapi_token, created_at, revoked_at}]}`, written atomically (0600 temp
  file, fsync, rename; a lock file serialises writers). It stores the MCP token only as
  sha256, and the user's own DeskAPI token (created with `make create-token`), which the
  server needs to call DeskAPI as that user. The server refuses to start if the file is
  missing, invalid, a symlink, accessible by group/others, owned by a user other than root
  or the server's effective uid, or in a directory writable by group/others. The SDK's
  `BearerAuthBackend`/`RequireAuthMiddleware` run our `RegistryTokenVerifier` (format check,
  sha256 lookup, `hmac.compare_digest`, revoked → refused); every failure is the same 401
  with `WWW-Authenticate: Bearer …` and `{"error": "invalid_token", …}`. `AuthSettings` has
  no `resource_server_url`, so no OAuth metadata is served. The registry is re-read when its
  inode/size/mtime/mode changes (one `stat` per request), so `tokens revoke` works on the
  next request without a restart (through a Docker Desktop bind mount the change reaches the
  container about 0.1 s later); a file that turns bad fails closed. The client's `mcp_`
  token is never passed to DeskAPI, and a `dk_` token sent to the MCP server is a 401 (MCP
  spec: "MUST NOT accept or transit any other tokens"). The role is always the one DeskAPI
  reports for the mapped user. `DESKAPI_TOKEN` is ignored over HTTP and the DeskAPI client
  has no default token there, so a request can never fall back to an operator's token.
- CLI: `deskapi-mcp tokens add --name NAME --deskapi-token-file PATH|- [--no-verify]` checks
  the DeskAPI token with `GET /me` first (unless `--no-verify`) and prints the new token once
  on stdout (nothing else there); `tokens list` (no secrets); `tokens revoke
  --id|--name`. `--file` overrides `MCP_TOKENS_FILE`.
- **OAuth (optional, step C9):** Keycloak in Docker as the authorization server, with
  deskapi-mcp as the resource server (RFC 9728 metadata, audience check). Done only if time
  allows.

### 3.6 Compact responses and their size

Amounts are cents plus a formatted EUR string. Ids replace nested objects, and empty fields
are dropped. Default `limit` is 20, maximum 50, with an opaque `next_cursor`.
`scripts/measure_tokens.py` calls every tool on seeded data and writes
`docs/response-sizes.md`: bytes and tokens, raw DeskAPI JSON next to our output. Tokens are
counted with a local tokenizer (`tiktoken`), labelled as an estimate of Claude tokens (§6
item 14).

## 4. Layout

```
deskapi-mcp/
  pyproject.toml  uv.lock  Dockerfile  docker-compose.yml  Makefile  README.md  .env.example
  src/deskapi_mcp/
    __main__.py  cli.py          # transports, tokens subcommand
    config.py
    client.py                    # DeskAPI HTTP client: headers, timeouts, error parsing
    errors.py                    # DeskAPI code → agent message
    untrusted.py                 # sanitise + fence
    shaping.py                   # compact response builders, money formatting
    roles.py                     # role → visible tools, resources, prompts
    auth.py                      # MCP token registry, HTTP bearer → DeskAPI user mapping
    access.py                    # per-request identity + role filter (SDK middleware)
    identity.py request_identity.py  # RequestIdentity, cached /me user
    server.py                    # MCPServer app, instructions, registration, HTTP app
    tools/  orders.py refunds.py reports.py reservations.py promo_codes.py receipts.py
    resources.py  prompts.py
    templates/*.md
  tests/
    unit/          # respx-mocked DeskAPI + in-memory MCP client
    integration/   # real DeskAPI + SDK client over stdio and HTTP (marker: integration)
    fixtures/injections.json
  scripts/measure_tokens.py
  docs/  PLAN.md  SECURITY.md  response-sizes.md  inspector/*.png
```

In the DeskAPI repo: `.mcp.json` (project scope, `uv run --directory ../deskapi-mcp
deskapi-mcp`, `${DESKAPI_TOKEN}` with no default), and the `ask` rules in
`.claude/settings.json`. DeskAPI's backend needs no changes for this. If a gap shows up, it
is changed with its own skills (new-endpoint, api-contract snapshot).

## 5. Steps

Each step uses one implementer and one reviewer subagent and is written test-first. The work
stops after each step for a summary.

| # | Step | Model | Done when |
|---|---|---|---|
| C1 | Repo skeleton: `git init` (repo-local identity), uv project, pinned `mcp`, ruff, pytest, `config.py`, `client.py` (auth headers, `X-DeskAPI-Client: mcp`, request id, timeouts, error parsing), stdio entry point with one `whoami` tool | Sonnet | `uv run pytest` green; the server starts over stdio and the SDK client lists `whoami` |
| C2 | `errors.py`, `untrusted.py`, `shaping.py`: pure functions | Opus | Every DeskAPI error code is mapped; all injection fixtures sanitised and fenced; fence-forgery tests |
| C3 | Read tools: `search_orders`, `get_order`, `explain_price`, `list_reservations`, `get_sales_report`, with annotations and role metadata | Sonnet | Unit test per tool through the in-memory client with mocked DeskAPI; pagination and compaction tested |
| C4 | Write tools: `refund_order` (preview/confirm, amount match, reason rule, idempotency key, session limit), `resend_receipt`, `create_promo_code` | Opus | Tests: no write without confirm, mismatch → new preview, replay, limit hit, 403/409/429 mapped |
| C5 | Resources (`orders/{id}`, `policies/refunds`, `templates/*`) and prompts (2–3) | Sonnet | Listed and read through the client; templates contain no customer data |
| C6 | Roles and HTTP: `/me` role cache, per-role tool list, hidden-tool call refused, Streamable HTTP transport, MCP token registry + `tokens add`, Origin check, `${…}` guard | Opus | Tests per role (analyst sees no `refund_order`, and calling it is refused), bad/missing bearer → 401, no token passthrough; `user_key` and `get_client` come from the same per-request context (see §6 item 10) |
| C7 | Docker (Dockerfile, compose on DeskAPI's network) and integration tests with the real SDK client over stdio and HTTP against a running, seeded DeskAPI. The tests create their own order, pay it, refund it, and check the audit row `source=mcp` and the injection end-to-end. Compose: the token registry must be owned by the container's user with mode 0600 in a private directory (done: host directory bind-mounted read-only, `user:` = host uid:gid; Docker secrets mounted 0444 are refused), `MCP_HOST=0.0.0.0`, and `MCP_ALLOWED_HOSTS` for the Host used container-to-container (`deskapi-mcp:8765`) | Opus | `make test-integration` green on both transports (also against the container with `MCP_URL`) |
| C8 | Token-size report, `docs/SECURITY.md`, README, `.mcp.json` + `ask` rules in DeskAPI, MCP Inspector check with screenshots, GitHub repo `deskapi-mcp` | Sonnet | **Done** (§6 item 14): report committed; `claude mcp list` shows `deskapi` from the project scope (pending approval); screenshots in `docs/inspector/` |
| C8b | Client-side guardrails in DeskAPI's Claude Code config: deny rules for `.env*` (with `!.env.example`), `.local/` and token files, `ask` for raw network Bash, PreToolUse hook `deskapi_guard.py` (write tools: deny without a human, `ask` otherwise, audit line; Bash/Monitor: no token use, no direct DeskAPI HTTP; file tools: no secrets paths) with tests in CI; `requiresUserInteraction` `_meta` on the write tools | Opus | **Done** (§6 item 15): hook tests green (`make test-hooks` in DeskAPI, also in its CI); unit and integration suites green; `claude -p` runs showed the hook blocking a direct `curl` and the deny rules with the `.env.example` carve-out; `docs/SECURITY.md` §6 |
| C9 | *(optional)* OAuth via Keycloak in Docker | Opus | Only if time remains after C8 |

## 6. Decisions taken (without asking, per the standing instruction)

1. Separate repository at `../deskapi-mcp`, the path the GUIDE's `.mcp.json` example already
   uses.
2. Roles: the tool is hidden **and** refused by the server, and DeskAPI's 403 is the real
   guard (§3.1).
3. Every real refund needs `confirm=true` plus the previewed amount, not only refunds over
   200 EUR. This is stricter than the task, because injection can target small amounts too
   (GUIDE E7).
4. HTTP authentication with tokens issued by the MCP server and mapped to a DeskAPI user. No
   passthrough (§3.5). OAuth is optional.
5. Stateless confirm flow (no server-side pending state), so it works under the 2025-11-25
   and 2026-07-28 protocol versions.
6. C1: env vars `DESKAPI_URL`, `DESKAPI_TOKEN`, `DESKAPI_CONNECT_TIMEOUT` (3 s),
   `DESKAPI_REQUEST_TIMEOUT` (15 s). A config error exits with code 2 and a message on stderr
   that never contains the token or the URL's userinfo. Plain `http` to a non-loopback host
   only gives a warning.
7. C1 client: callers cannot override `Authorization`, `X-DeskAPI-Client` or `X-Request-ID`,
   and redirects are never followed, so the token cannot be sent to another host. The `httpx`
   and `httpcore` loggers are set to WARNING, so URLs with customer e-mails are not logged.
   Requests can carry their own DeskAPI token (checked against the `dk_` format) for the
   per-user HTTP mode in C6.
8. C2 helpers: `errors.describe_error` / `to_tool_error` build every text from DeskAPI's
   `code`, status, `details` and `Retry-After`, never from its `message` (only unknown codes
   fall back to hint/message); any 401 means the server's own token is bad; refs are the last
   8 characters of the request id. `untrusted.FenceContext` gives one 64-bit nonce per
   response; the data's `<<untrusted` / `<<end` and look-alikes (fullwidth or angle-quote
   brackets, spaces or combining marks, one bracket) become `[untrusted` / `[end`, so the
   fence cannot be forged. Sanitising strips Cc/Cf/Cs/Co/Cn and default-ignorable code points, except Cn in
   U+1F000–1FAFF (emoji newer than Python's Unicode database). Limitation: other characters
   assigned after that Unicode version are still stripped as Cn until Python is upgraded.
   A double look-alike bracket before `end` / `untrusted` (ASCII or fullwidth letters) is
   always neutralised; a single one only in the marker shape `end:` / `untrusted:`. Limits: comment 600, name 120, refund reason 300. Product names and
   SKUs are cleaned (invisible characters stripped, length capped) but not fenced. `shaping`
   pairs `<name>_cents` with `<name>` ("12.34 EUR"), shortens timestamps to UTC seconds and
   drops empty fields; the sales report switches from `by_day` to ISO `by_week` above 31
   days. `tests/fixtures/injections.json` is exported by `scripts/export_injections.py`.
9. C3 read tools (`tools/{orders,reservations,reports}.py`, each with `register(server, call)`;
   `tools/_common.py` holds the single `call()` choke point, annotations, date checks and
   `build()`, which turns KeyError/TypeError from a builder into a generic isError text).
   Tool `limit` is 1..50 (default 20) although DeskAPI allows 100; `status` enums mirror the
   OpenAPI ones; dates are strict `YYYY-MM-DD` within 2000-01-01..2100-12-31 and
   `date_from <= date_to`, all checked before any HTTP call (the 366-day cap on the sales
   report is left to DeskAPI's own 422, which `errors.py` explains). `get_order` fetches the
   order and the first 20 history events concurrently. Every tool has all four hints
   (readOnly, idempotent, not destructive, openWorld). `roles.TOOL_ROLES` records the roles
   per tool (sales report: analyst + manager); filtering is C6. Tools return `dict[str, Any]`:
   MCPServer 2.4.1 then generates the output schema `{type: object, additionalProperties:
   true}` (fenced fields may be str or object) and sends both `structuredContent` and a
   compact one-line JSON text block. Argument validation errors come back as `isError`
   results (pydantic text), not protocol errors.
10. C4 write tools (`tools/{refunds,receipts,promo_codes}.py`, `limits.py`).
    `refund_order`: items accept `[{order_item_id, quantity?}]` and bare ids (mixed is fine),
    normalised to objects sorted by id; 1..50, unique, strict ints. `reason` ≤1000 raw
    characters (DeskAPI's limit), stripped, non-empty, no NUL / lone surrogates.
    `confirm`/`confirm_amount_cents` are strict (no `"true"` coercion). The idempotency key is
    `mcp-` + sha256 of canonical JSON `{v:1, user_id, order_id, items: sorted [id, qty|null] or
    null, reason}`; it is sent on the dry runs and the real call. Consequence: repeating the
    exact same request (same lines, quantities and reason) later replays the first refund
    instead of making a second one; a genuinely separate refund needs its own reason. The
    user comes from `GET /me`: `identity.make_current_user(call, cache, user_key)` caches the
    whole `CurrentUser` (id, role, email, name) 60 s in `MeCache`; `user_key` is a per-call
    getter like `get_client` (stdio: the constant `"stdio"`; C6 returns the mapped user).
    Confirm order: local checks → `/me` → dry run → replay? (reported, no slot needed, even at
    the limit) / amount mismatch? / >200 EUR with a reason under 20 stripped characters?
    (each ends without a real call) → reserve a rate-limit slot (atomic, `threading.Lock`,
    immediately before the real call, so concurrent confirms cannot overshoot) → real call.
    The slot is released after a definite DeskAPI refusal (4xx), a connection that never
    opened, or a replay; it is kept after a success, any 2xx (even an unreadable body: the
    tool then says the refund was probably made), a timeout, a read/write/protocol error, a
    5xx or a cancellation (the refund may have happened). The client now tells "not sent"
    (`ConnectError`, `ConnectTimeout`, `PoolTimeout` → `unreachable`) from "sent, answer
    lost" (other timeouts → `timeout`; other `httpx` errors → `interrupted`, with the
    check-state text). The limiter is per process and resets on restart.
    **Known limitation (race):** between the confirm's dry run and the real call another
    refund can commit. DeskAPI locks the order, recomputes, enforces its caps and the key
    makes retries replay, but the amount can change in either direction: shipping is added
    to the refund that leaves no refundable units, so "refund line A" can come out larger
    than confirmed. The tool compares the real amount with `confirm_amount_cents` and puts a
    prominent `amount_differs_from_confirmed` first in the result. The real fix is a
    backend `expected_amount_cents` check on the refund request (future DeskAPI change).
    "Order changed" is otherwise detected only through the amount (the flow is stateless).
    The preview's `confirm_with` holds every argument except `reason` (not echoed raw; the
    reason is fenced in the result) and is omitted for replays, for amount mismatches, and
    for >200 EUR refunds with a short reason (`reason_too_short` explains). `refund_limit_exceeded` now names the
    `refund-over-limit` template. `errors.to_tool_error` returns `DeskAPIToolError` (a
    `ToolError` with `code`, `status`, `maybe_applied`). `promo_code_exists` warns that an
    earlier failed or timed-out create probably succeeded. `resend_receipt`: no confirm.
    `create_promo_code` refuses non-managers early from the cached `/me` role (before the
    preview); DeskAPI's 403 stays the real guard. The early refusal drops that user's cache entry (a just-promoted
    manager is not refused for the TTL), and every write tool goes through
    `identity.invalidating_call`, which drops it on any DeskAPI 401/403. **C6 must derive
    `user_key` and `get_client` (the token) from the same per-request context**, or key the
    cache by a token fingerprint, so one user's cached id/role (idempotency key, rate limit,
    role check) is never paired with another user's token.
    `create_promo_code`: validated locally with DeskAPI's limits (code ASCII → strip →
    upper → `^[A-Z0-9_-]{3,32}$`; percent_bp 1..10000, amount 1..100,000,000, min order
    0..100,000,000, max_uses 1..1,000,000, strict ints; times ISO 8601 with a timezone in
    [2000-01-01, 2101-01-01) UTC, sent as UTC `+00:00`; valid_to after valid_from or after
    the local now); only the given fields are sent. Without confirm: `{preview, summary,
    would_create, next_step}`, no HTTP; with confirm: `{outcome: "created", …promo}`. The
    server `instructions` describe the two-step write flow.
11. C5 resources and prompts (`resources.py`, `prompts.py`, `templates/`). SDK 2.4.1:
    `server.resource(uri)` is static without `{vars}` and a template with them; concrete
    resources are matched first; `{x}` rejects `..`, absolute paths and NUL (unknown
    resource, -32602). A `ResourceError` message reaches the client (-32603; a
    `ResourceNotFoundError` is -32602); any other exception becomes a generic "Error creating
    resource". Hence parameters are `str`, validated by hand (pydantic errors would be hidden),
    and `ToolError`s from `call` are re-raised as `ResourceError` (404 → not found). Prompts:
    non-`MCPError` exceptions are replaced by "Error rendering prompt", so validation raises
    `MCPError(INVALID_PARAMS)`. Order id: 1..18 digits, positive. Template names are keys of a
    fixed dict (`resources.TEMPLATES`), never joined into a path; the error lists the valid
    names without echoing the input. `get_order` and the resource share `orders.fetch_order`.
    Policy: the header line carries version and date; text is only passed through `sanitise`.
    Prompt checks: order number `DA-` + 6..18 digits (upper-cased, as DeskAPI formats them);
    `week_start` must be a Monday (ISO weeks, matching `by_week`), 2000-01-01..2100-12-31;
    question ≤5000 characters in, 1000 kept, non-empty after cleaning. Template placeholders
    are limited to `resources.PLACEHOLDERS` (tested; no data, e-mails or tokens).
    `roles.RESOURCE_ROLES` / `PROMPT_ROLES` hold the metadata (weekly report: analyst +
    manager; double charge: support + manager); C6 filters. Error and `next_step` texts name
    templates by their full `deskapi://templates/<name>` URI.
    Review fixes: prompts reject undeclared arguments with -32602 (`_StrictPrompt`); the weekly prompt
    also needs the previous week and the week end inside the date range; the policy is capped at
    20,000 characters.
12. C6 roles and HTTP (`access.py`, `auth.py`, `request_identity.py`). SDK 2.4.1 findings:
    `MCPServer(middleware=[...])` takes server middleware that runs inline around every
    request, before argument validation; `mcp.server.MethodMiddleware` gives typed hooks
    (`on_list_tools`, `on_call_tool`, `on_read_resource`, `on_get_prompt`, …), the SDK's
    intended way to hide tools per caller. `ctx.request` is the Starlette request on both
    HTTP paths (handshake and 2026-07-28), so the verified `AuthenticatedUser` is read from
    `ctx.request.scope["user"]` rather than from the `get_access_token()` context variable.
    In stateless mode the per-request server task runs in the session manager's task
    group, so we do not rely on context variables crossing that boundary: our middleware
    sets the identity inside the request's own handler chain.
    **Identity:** `identity_middleware` (outermost) resolves one `RequestIdentity` per
    request (stdio: `STDIO_IDENTITY`, key `"stdio"`, token `None` = `DESKAPI_TOKEN`; HTTP:
    key `mcp:<token id>:<sha256(dk token)[:16]>`, so an edited registry entry never reuses
    the old cached user, and the mapped `dk_` token from `MappedAccessToken`) and sets it in
    a context variable for the rest of the chain; no identity on an HTTP request → -32600,
    never a fallback. `make_call` sends `identity.deskapi_token` on every DeskAPI request
    and `CurrentUserGetter` keys the `/me` cache by `identity.user_key`: both read the same
    object, so the item-10 pairing problem cannot occur. The refund limiter stays keyed by
    the DeskAPI user id from `/me` (two MCP tokens for one DeskAPI user share a window).
    **Filter:** `RoleFilter(MethodMiddleware)` (inside it) — see §3.1. The tool-level early
    refusal in `create_promo_code` stays as defence in depth. Refusals and write-tool calls
    are logged with the token label and user key (never a token). The server
    `instructions` are role-neutral ("use what this server lists for you"). **Settings:** `MCP_HOST`,
    `MCP_PORT` (1..65535), `MCP_TOKENS_FILE`, `MCP_ALLOWED_ORIGINS` (`scheme://host[:port|:*]`),
    `MCP_ALLOWED_HOSTS` (`host[:port|:*]`), validated; `load_settings(transport="http")` drops
    `DESKAPI_TOKEN`. `MeCache.put/keys` were added for tests. Tests: per-role visible sets,
    refusals, `/me` failures, the bypassed-filter 403, registry (perms, atomic write,
    reload, revocation, no secrets in logs/errors), CLI, and HTTP in process (httpx2
    `ASGITransport` + the SDK client; respx for DeskAPI), including three tokens used
    concurrently with `asyncio.gather` (own role list, own `/me`, own data, own rate-limit
    bucket, DeskAPI sees only the mapped `dk_` tokens). Not done: no rate limit on failed
    bearer attempts.
13. C7 Docker and integration tests. **Image:** two stages on `python:3.12-slim`; uv 0.13.17
    installs from `uv.lock` (`--frozen --no-dev --no-editable`, bytecode compiled) into
    `/opt/venv`, which is all the runtime stage gets (no sources, tests or uv). Default user
    10001, `ENTRYPOINT ["deskapi-mcp"]`, `CMD ["--transport", "http"]`, `MCP_HOST=0.0.0.0`,
    `EXPOSE 8765`, `HEALTHCHECK` with python `urllib` on `http://127.0.0.1:$MCP_PORT/healthz`
    (loopback Host, always allowed). **Compose** (project `deskapi-mcp`): DeskAPI's network as
    an external network (`DESKAPI_NETWORK`, default `deskapi_default`, alias `deskapi-mcp`),
    `DESKAPI_URL=http://api:8000`, `MCP_ALLOWED_HOSTS=deskapi-mcp:8765`, port only on
    `127.0.0.1:${MCP_HOST_PORT:-8765}`; read-only root fs, `/tmp` tmpfs, `cap_drop: ALL`,
    `no-new-privileges`, no secrets. **Registry:** the host directory `MCP_TOKENS_DIR`
    (default `./.local/docker`) is bind-mounted read-only at `/run/deskapi-mcp/tokens` and the
    container runs as the host `uid:gid` (`MCP_UID`/`MCP_GID`, required, filled in by the
    Makefile from `id`), so the server's owner/mode checks pass unchanged and host-side
    `tokens add` / `revoke` apply live. A directory, not a single-file mount: the registry is
    replaced atomically (new inode), which a file bind mount would not follow. Copy-at-start
    was rejected because revocation would then need a restart. Make: `docker-build`,
    `docker-up` (refuses to start without a registry), `docker-down`, `docker-logs`,
    `tokens-add NAME= DK_FILE=` and `tokens-list` (on the host, so the file is owned by you).
    **Bug found and fixed:** `MCP_ALLOWED_ORIGINS` / `MCP_ALLOWED_HOSTS` set in the real
    process environment were JSON-decoded by pydantic-settings' env source before our
    validator ran, so `a,b` or an empty value failed at startup (unit tests only passed dicts
    to `load_settings`); the fields are now `Annotated[..., NoDecode]`, with tests through
    `os.environ`. **Integration tests** (`tests/integration/`, marker `integration`, excluded
    by `addopts = -m 'not integration'`; `make test-integration`): config `DESKAPI_URL`,
    `DESKAPI_TOKENS_FILE`; skipped with the reason (session autouse fixture, so the default run
    never touches the network) if DeskAPI is down or the tokens file is missing. Fixtures: the
    first DeskAPI user per role; stdio via `StdioServerParameters` (`python -m deskapi_mcp`,
    one subprocess per test); one HTTP server subprocess per session on a free port with a
    `tmp_path` registry (0700 dir) written by `auth.add_token`, waited for via `/healthz`,
    terminated at the end, and its log checked for token values. With `MCP_URL` +
    `MCP_TOKENS_FILE` the same HTTP tests run against an already running server (the
    container): tokens are added to its registry and revoked afterwards (the tests wait up to
    3 s for the bind mount to show a change). Tests create their own orders via REST as
    support (cheapest product with stock, qty 1, `mcp-integration+<hex>@example.test`) and
    pay them; they stay in the dev DB. Coverage: per-role lists = `roles.py` and `whoami`;
    read tools, resources, sales-report refusal; refund preview → wrong amount → confirm →
    replay with audit `refund.created` `source=mcp`, actor = support, `request_id` `mcp-…`;
    analyst refused with no `refund.denied`, then DeskAPI's own 403 + `refund.denied` via REST;
    injection payloads compared with the local `FenceContext` for the same nonce (one fence,
    invisible characters gone, preview writes nothing); HTTP 401s (none, `dk_`, revoked),
    403/421 Origin/Host, `/healthz`; `resend_receipt` 202 then the wait seconds; support and
    manager concurrently on one server, each refund audited under its own user.
    **C7 review fixes:** `revoke_token` also blanks the entry's `deskapi_token` (id, name,
    hash and `revoked_at` stay), and an entry without one is inactive whatever `revoked_at`
    says, so a revoked entry or a copied file never holds a usable DeskAPI token; `tokens
    list` shows such a hand-edited entry as "disabled". `Settings` reads only the values
    given to it (`settings_customise_sources` returns `init_settings`): `load_settings(env)`
    alone decides, and the CLI passes `os.environ`. Uvicorn access lines for `/healthz` are
    filtered out (Docker probes it every 10 s); other access lines stay. The base image is
    pinned by digest (one `ARG PYTHON_IMAGE` for both stages); compose passes
    `MCP_REFUND_RATE_LIMIT`; `make docker-up` refuses uid 0. Tests: `make test-integration`
    sets `MCP_IT_REQUIRED=1`, so a missing DeskAPI fails instead of skipping; the HTTP
    fixture's `try` covers issuing tokens and startup, the local registry and log are deleted
    after the secret scan, and each stdio server's stderr is captured and scanned too; the
    concurrent test uses the second support user; a test that meets the server's refund limit
    (a long-running container keeps it across runs) is skipped with that reason; the
    reservation check creates and releases its own hold; the injection cases add
    `inj-rtl-override` and two fence forgeries (a closing marker with a made-up nonce, a
    fake opening marker), which must come back neutralised inside one real fence.
    Re-review: a refund-limit hit is skipped only against an external server (`MCP_URL`)
    without `MCP_IT_REQUIRED`; otherwise it fails. The HTTP server the tests start runs with
    `MCP_REFUND_RATE_LIMIT=2` (each user refunds at most twice through it, all users together
    three times), so a shared-bucket limiter fails the suite (checked by mutation). Every
    registry write blanks the DeskAPI token of each revoked entry (migrates older files);
    lookup reports a blank entry without `revoked_at` as "disabled token", not "revoked".
14. C8 finishing step. **Descriptions:** `explain_price` names
    `deskapi://templates/price-explanation` for the customer reply and `get_order` points to
    `deskapi://templates`. This is in the descriptions (sent once per `tools/list`), not in
    every result. **Sizes** (`scripts/measure_tokens.py`, `docs/response-sizes.{md,json}`):
    - Method: the SDK client over stdio, one server per role; DeskAPI's raw JSON for the same
      data; local `tiktoken` o200k/cl100k (dev dependency) labelled as estimates of Claude
      tokens (no API key, no paid service).
    - Data: the script creates its own synthetic orders, including a 5000-character comment
      with the seeded payloads.
    - Result: the largest response is `search_orders` `limit=50` at about 5.1k tokens, far
      under Claude Code's 10k warning and 25k limit. Compaction wins on long comments
      (`get_order` 38% of raw) and on long reports (`by_week`, about 41%).
    - Flat responses (`search_orders`, `explain_price`, short reports, refund previews) are
      30–110% *larger* than raw: EUR strings sit next to the cents, and the fences add about
      25 tokens per row. Kept on purpose. If lists must shrink, drop the duplicate cents in
      rows (not done).

    **Security write-up:** `docs/SECURITY.md` covers the threat model, 15 layers with code
    and tests, what the server cannot solve, and what the client must do.

    **DeskAPI repo:** `.mcp.json` as in GUIDE §3.6 (plus `"type": "stdio"`), and
    `.claude/settings.json` with:
    - `ask` for `refund_order`, `create_promo_code` and `resend_receipt` (outward-facing);
    - `allow` for the six read-only tools, listed by name and not `mcp__deskapi__*`, so a
      future write tool is not allowed by accident.

    The syntax is from the permissions docs: `mcp__<server>__<tool>`, and project `ask`
    rules apply before trust, `allow` rules only after it. The rest of GUIDE §5.4's baseline
    (deny `.env`/`.local`, Bash asks, hooks) is part D. `claude mcp get deskapi` shows
    "Pending approval": it was not approved on the user's behalf.

    **Inspector 2.20.0:**
    - CLI outputs over stdio (the `.mcp.json` command, run from `../deskapi`) and HTTP (a
      throwaway registry and `mcp_` tokens, revoked and deleted afterwards).
    - The CLI checks its own tool list first, so an analyst's `refund_order` stops at
      `tool_not_found`. The server-side refusal is therefore shown with a raw JSON-RPC
      call.
    - Web UI screenshots were taken headlessly with Playwright and the local Chrome, over
      stdio, with a launcher that reads the token itself, so the UI never holds a token.
      Each PNG was checked by eye.
15. C8b client-side guardrails (in `../deskapi`, documented in `SECURITY.md` §6). The hook
    input has `permission_mode` but no documented signal for a non-interactive run, so the
    hook denies write tools in `dontAsk` and `bypassPermissions` and when the mode is missing
    or unknown, and returns `ask` otherwise; Claude Code denies an unanswerable prompt in
    `claude -p` itself. The write-tool hook has `onFailure: "block"`; the Bash, Monitor and
    file-tool hook fails open on a crash, because the deny and ask rules still apply and a
    broken hook should not stop all development. Input that is not JSON exits 2 for every
    tool. The audit log keeps the reason's length, not its text (customer text, injections),
    and the full `tool_name`; it is opened with `O_NOFOLLOW` and re-chmodded 0600 on every
    write, and a symlinked or unwritable log denies the call. Deny rules: relative `.env` and
    `.env.*` followed by `!.env.example` (a gitignore negation carves out of relative rules
    from the same file, not out of `/`, `~/` or `//` rules), so `.env.example` stays
    readable; the `//**/` rules are narrowed to `deskapi-mcp/.local/**` and
    `deskapi-mcp/.env*`, plus `tokens*.json` and `mcp_tokens*` anywhere. Content rules for
    auth headers and DeskAPI's address apply only when a network client runs, and git commit
    messages are not scanned for paths, which keeps `grep "Authorization:"` and
    `git commit -m "fix .env"` usable. Bash checks are string matching and say so; the
    boundary stays the server and DeskAPI. Server side, the three write tools carry
    `_meta["anthropic/requiresUserInteraction"] = true` (`tools/_common.py` `write_meta`):
    Claude Code then prompts on every call even in `bypassPermissions` and ignores allow
    rules. Other clients may ignore the key. It adds about 50 bytes per write tool to
    `tools/list` (`response-sizes.md`, not re-measured).
