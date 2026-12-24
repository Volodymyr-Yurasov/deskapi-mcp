"""Fake `claude`, `docker` and `uv` for `test_dev_http.py`, run as a script.

    python devhttp_fakes.py <claude|docker|uv|_server> args...

Each call is appended to `$FAKE_DIR/calls.jsonl` (program, args, cwd, a few env values).
stdin is never recorded. Behaviour switches (env):

- FAKE_CLAUDE_ADD=fail, FAKE_CLAUDE_REMOVE=fail
- FAKE_DOCKER_UP=fail, FAKE_DOCKER_DOWN=fail, FAKE_DOCKER_LOGS=leak|fail
- FAKE_UV_ADD=fail|garbage|noid, FAKE_UV_LIST=fail
- FAKE_SERVER=ok|unhealthy|crash|leak|sleep (sleep: alive, never binds the port)

`claude` keeps its entries the way Claude Code does, in `$CLAUDE_CONFIG_DIR/.claude.json`
under `projects[<cwd>].mcpServers`. `docker` models compose projects in
`$FAKE_DIR/docker.json` (`{project: {"pid": ...}}`). Every token here is fake.
"""

import http.server
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

FAKE_DIR = Path(os.environ["FAKE_DIR"])
ENV_KEYS = (
    "MCP_TOKENS_DIR",
    "MCP_UID",
    "MCP_GID",
    "MCP_HOST_PORT",
    "MCP_TOKENS_FILE",
    "MCP_PORT",
    "MCP_HOST",
    "MCP_NETWORK_ALIAS",
    "DESKAPI_URL",
)


def record(prog: str, args: list[str]) -> None:
    entry = {
        "prog": prog,
        "args": args,
        "cwd": os.getcwd(),
        "env": {k: os.environ[k] for k in ENV_KEYS if k in os.environ},
    }
    with open(FAKE_DIR / "calls.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def fail(var: str, value: str = "fail") -> bool:
    return os.environ.get(var) == value


# --- claude ----------------------------------------------------------------------------------


def claude(args: list[str]) -> int:
    db_path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    db = json.loads(db_path.read_text()) if db_path.exists() else {}
    servers = db.setdefault("projects", {}).setdefault(os.getcwd(), {})
    servers = servers.setdefault("mcpServers", {})
    if args[:2] == ["mcp", "add-json"]:
        if fail("FAKE_CLAUDE_ADD"):
            print("error: cannot write config", file=sys.stderr)
            return 1
        name, config = args[2], json.loads(args[3])
        if name in servers:
            print(f"MCP server {name} already exists in local config", file=sys.stderr)
            return 1
        servers[name] = config
        db_path.write_text(json.dumps(db))
        print(f"Added {config['type']} MCP server {name} to local config")
        return 0
    if args[:2] == ["mcp", "remove"]:
        if fail("FAKE_CLAUDE_REMOVE"):
            print("error: config is locked", file=sys.stderr)
            return 1
        name = args[2]
        if name not in servers:
            print(f'No MCP server named "{name}" in local scope', file=sys.stderr)
            return 1
        del servers[name]
        db_path.write_text(json.dumps(db))
        print(f"Removed MCP server {name} from local config")
        return 0
    return 2


# --- docker ----------------------------------------------------------------------------------


def _projects() -> dict:
    path = FAKE_DIR / "docker.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _save_projects(projects: dict) -> None:
    (FAKE_DIR / "docker.json").write_text(json.dumps(projects))


def _last_token() -> str:
    path = Path(os.environ["MCP_TOKENS_DIR"]) / "mcp_tokens.json"
    return json.loads(path.read_text())[-1]["token"]


def docker(args: list[str]) -> int:
    projects = _projects()
    if args[:2] == ["ps", "-q"]:
        label = args[args.index("--filter") + 1]
        project = label.rsplit("=", 1)[1]
        if project in projects:
            print("c0ffee" + str(abs(hash(project)))[:6])
        return 0
    assert args[:2] == ["compose", "-f"] and args[3] == "-p", args
    assert (Path.cwd() / args[2]).is_file(), args
    project, action = args[4], args[5:]
    if action[:1] == ["up"]:
        if fail("FAKE_DOCKER_UP"):
            print("Error response from daemon: boom", file=sys.stderr)
            return 1
        port = os.environ["MCP_HOST_PORT"]
        proc = subprocess.Popen(
            [sys.executable, __file__, "_server", port],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        projects[project] = {"pid": proc.pid}
        _save_projects(projects)
        return 0
    if action[:1] == ["down"]:
        if fail("FAKE_DOCKER_DOWN"):
            print("Error response from daemon: cannot stop", file=sys.stderr)
            return 1
        pid = (projects.pop(project, None) or {}).get("pid")
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
                time.sleep(0.2)
            except ProcessLookupError:
                pass
        _save_projects(projects)
        return 0
    if action[:1] == ["logs"]:
        if fail("FAKE_DOCKER_LOGS"):
            print("Error response from daemon: no such container", file=sys.stderr)
            return 1
        print("deskapi-mcp-1  | INFO Uvicorn running")
        if fail("FAKE_DOCKER_LOGS", "leak"):
            print(f"deskapi-mcp-1  | oops {_last_token()}")
        return 0
    return 2


# --- uv (deskapi-mcp) ------------------------------------------------------------------------


def _strip_run(args: list[str]) -> list[str]:
    assert args[0] == "run", args
    rest = args[1:]
    if rest[:1] == ["--directory"]:
        rest = rest[2:]
    assert rest[0] == "deskapi-mcp", rest
    return rest[1:]


def _load(path: Path) -> list[dict]:
    return json.loads(path.read_text()) if path.exists() else []


def tokens(path: Path, action: list[str]) -> int:
    entries = _load(path)
    if action[0] == "add":
        dk = sys.stdin.read().strip()
        if not re.fullmatch(r"dk_[A-Za-z0-9_-]{43}", dk):
            print("deskapi-mcp: the DeskAPI token has the wrong format", file=sys.stderr)
            return 2
        if fail("FAKE_UV_ADD"):
            print("deskapi-mcp: DeskAPI refused the token (HTTP 401).", file=sys.stderr)
            return 1
        name = action[action.index("--name") + 1]
        token = "mcp_" + secrets.token_urlsafe(32)
        entry = {
            "id": "tok_" + secrets.token_hex(6),
            "name": name,
            "token": token,
            "dk": dk,
            "revoked": False,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([*entries, entry]))
        print("Verified: DeskAPI user id 1, role x.", file=sys.stderr)
        if not fail("FAKE_UV_ADD", "noid"):
            print(f"Added token {entry['id']} ({name}) to {path}.", file=sys.stderr)
        print("no token here" if fail("FAKE_UV_ADD", "garbage") else token)
        return 0
    if action[0] == "list":
        if fail("FAKE_UV_LIST") or not path.exists():
            print("deskapi-mcp: MCP_TOKENS_FILE cannot be read.", file=sys.stderr)
            return 2
        print(f"{'id':<16} {'name':<32} {'created':<20} status")
        for e in entries:
            status = "revoked 2026-01-01T00:00:00Z" if e["revoked"] else "active"
            print(f"{e['id']:<16} {e['name']:<32} {'2026-01-01T00:00:00Z':<20} {status}")
        return 0
    if action[0] == "revoke":
        key, value = action[1].lstrip("-"), action[2]
        for e in entries:
            if e[key] == value and not e["revoked"]:
                e["revoked"] = True
                e["dk"] = ""
                path.write_text(json.dumps(entries))
                print(f"Revoked {e['id']} ({e['name']}) at 2026-01-01T00:00:00Z.")
                return 0
        print("deskapi-mcp: No active token matches.", file=sys.stderr)
        return 2
    return 2


def uv(args: list[str]) -> int:
    rest = _strip_run(args)
    if rest[:1] == ["tokens"]:
        assert rest[1] == "--file"
        return tokens(Path(rest[2]), rest[3:])
    if rest[:2] == ["--transport", "http"]:
        port = rest[rest.index("--port") + 1] if "--port" in rest else os.environ["MCP_PORT"]
        mode = os.environ.get("FAKE_SERVER", "ok")
        if mode == "crash":
            print("deskapi-mcp: configuration error: boom", file=sys.stderr)
            return 2
        if mode == "sleep":
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            time.sleep(600)
            return 0
        if mode == "leak":
            last = _load(Path(os.environ["MCP_TOKENS_FILE"]))[-1]
            print(f"oops {last['token']}", file=sys.stderr, flush=True)
        serve(int(port), healthy=mode != "unhealthy")
        return 0
    return 2


# --- a /healthz server -----------------------------------------------------------------------


def serve(port: int, healthy: bool = True) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            ok = healthy and self.path == "/healthz"
            body = b'{"status": "ok"}' if ok else b"{}"
            self.send_response(200 if ok else 503)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print("INFO Uvicorn running", file=sys.stderr, flush=True)
    for _ in range(50):
        try:
            server = http.server.HTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            time.sleep(0.1)
    else:
        sys.exit(1)
    server.serve_forever()


if __name__ == "__main__":
    prog, argv = sys.argv[1], sys.argv[2:]
    if prog == "_server":
        serve(int(argv[0]))
        sys.exit(0)
    record(prog, argv)
    sys.exit({"claude": claude, "docker": docker, "uv": uv}[prog](argv))
