"""Fake `claude`, `docker` and `uv` for `test_dev_http.py`, run as a script.

    python devhttp_fakes.py <claude|docker|uv|_server> args...

Each call is appended to `$FAKE_DIR/calls.jsonl` (program, args, cwd, a few env values).
stdin is never recorded. Behaviour switches (env): FAKE_CLAUDE_ADD=fail,
FAKE_DOCKER_UP=fail, FAKE_UV_ADD=fail|garbage, FAKE_SERVER=ok|unhealthy|crash|leak.
Every token here is fake and made at runtime.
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


# --- claude ----------------------------------------------------------------------------------


def claude(args: list[str]) -> int:
    db_path = FAKE_DIR / "claude.json"
    db = json.loads(db_path.read_text()) if db_path.exists() else {}
    project = db.setdefault(os.getcwd(), {})
    if args[:2] == ["mcp", "add-json"]:
        if os.environ.get("FAKE_CLAUDE_ADD") == "fail":
            print("error: cannot write config", file=sys.stderr)
            return 1
        name, config = args[2], json.loads(args[3])
        if name in project:
            print(f"MCP server {name} already exists in local config", file=sys.stderr)
            return 1
        project[name] = config
        db_path.write_text(json.dumps(db))
        print(f"Added {config['type']} MCP server {name} to local config")
        return 0
    if args[:2] == ["mcp", "remove"]:
        name = args[2]
        if name not in project:
            print(f'No MCP server named "{name}" in local scope', file=sys.stderr)
            return 1
        del project[name]
        db_path.write_text(json.dumps(db))
        print(f"Removed MCP server {name} from local config")
        return 0
    if args[:2] == ["mcp", "get"]:
        name = args[2]
        if name not in project:
            print(f'No MCP server named "{name}".', file=sys.stderr)
            return 1
        print(f"{name}:\n  Type: {project[name]['type']}\n  URL: {project[name]['url']}")
        return 0
    return 2


# --- docker ----------------------------------------------------------------------------------


def docker(args: list[str]) -> int:
    pid_file = FAKE_DIR / "docker.pid"
    if args[:2] == ["compose", "up"]:
        if os.environ.get("FAKE_DOCKER_UP") == "fail":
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
        pid_file.write_text(str(proc.pid))
        return 0
    if args[:2] == ["compose", "down"]:
        if pid_file.exists():
            pid = int(pid_file.read_text())
            try:
                os.kill(pid, signal.SIGTERM)
                os.waitpid(pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
            pid_file.unlink()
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


def uv(args: list[str]) -> int:
    rest = _strip_run(args)
    if rest[:1] == ["tokens"]:
        path = Path(rest[2])
        assert rest[1] == "--file"
        action = rest[3:]
        entries = _load(path)
        if action[0] == "add":
            dk = sys.stdin.read().strip()
            if not re.fullmatch(r"dk_[A-Za-z0-9_-]{43}", dk):
                print("deskapi-mcp: the DeskAPI token has the wrong format", file=sys.stderr)
                return 2
            if os.environ.get("FAKE_UV_ADD") == "fail":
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
            print(f"Added token {entry['id']} ({name}) to {path}.", file=sys.stderr)
            if os.environ.get("FAKE_UV_ADD") == "garbage":
                print("no token here")
            else:
                print(token)
            return 0
        if action[0] == "list":
            if not path.exists():
                print("deskapi-mcp: MCP_TOKENS_FILE does not exist.", file=sys.stderr)
                return 2
            print(f"{'id':<16} {'name':<32} {'created':<20} status")
            for e in entries:
                status = "revoked 2026-01-01T00:00:00Z" if e["revoked"] else "active"
                print(f"{e['id']:<16} {e['name']:<32} {'2026-01-01T00:00:00Z':<20} {status}")
            return 0
        if action[0] == "revoke":
            token_id = action[action.index("--id") + 1]
            for e in entries:
                if e["id"] == token_id and not e["revoked"]:
                    e["revoked"] = True
                    e["dk"] = ""
                    path.write_text(json.dumps(entries))
                    print(f"Revoked {e['id']} ({e['name']}) at 2026-01-01T00:00:00Z.")
                    return 0
            print("deskapi-mcp: No active token matches.", file=sys.stderr)
            return 2
        return 2
    if rest[:2] == ["--transport", "http"]:
        port = rest[rest.index("--port") + 1] if "--port" in rest else os.environ["MCP_PORT"]
        mode = os.environ.get("FAKE_SERVER", "ok")
        if mode == "crash":
            print("deskapi-mcp: configuration error: boom", file=sys.stderr)
            return 2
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
