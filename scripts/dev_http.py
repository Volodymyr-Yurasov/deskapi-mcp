"""Try the Streamable HTTP transport from Claude Code in one command.

    uv run python scripts/dev_http.py up [--role support|analyst|manager] [--docker 1|0]
    uv run python scripts/dev_http.py down

`make dev-http ROLE=...` and `make dev-http-down` call this. `up`:

1. reads the role's seed `dk_` token from DeskAPI's `.local/tokens.json`
   (`DESKAPI_TOKENS_FILE`), never printing it;
2. issues an `mcp_` token named `dev-<role>` in the dev registry
   (`.local/dev-http/registry/mcp_tokens.json`), the seed going in on stdin;
3. starts the server: the compose service with `MCP_TOKENS_DIR` set to the dev registry
   directory (`--docker 1`, the default), or a local `deskapi-mcp --transport http`
   (`--docker 0`, pid and log in `.local/dev-http/run/`), and waits for `/healthz`;
4. registers it in Claude Code at local scope for the DeskAPI folder, as `deskapi-http`
   (`MCP_DEV_NAME`), with a `headersHelper` that prints the bearer header from a 0600 file
   (`.local/dev-http/claude/<name>.json`). The token is never on a command line and never in
   `~/.claude.json`.

A run first undoes the previous run, so a second `up` switches roles. A failure after the
token is issued revokes it and stops what was started. `down` unregisters the server,
stops it, revokes every `dev-*` token and deletes the header file; it is safe to run twice.

Settings (environment): DESKAPI_DIR (default ../deskapi), DESKAPI_TOKENS_FILE,
DESKAPI_URL (default http://127.0.0.1:8010), MCP_PORT (8765), MCP_DEV_NAME (deskapi-http),
DEV_HTTP_DIR (.local/dev-http), DEV_HTTP_HEALTH_TIMEOUT (seconds, 60).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ROLES = ("support", "analyst", "manager")
REPO = Path(__file__).resolve().parents[1]
DK_RE = re.compile(r"dk_[A-Za-z0-9_-]{43}")  # deskapi_mcp.config.TOKEN_RE
MCP_RE = re.compile(r"mcp_[A-Za-z0-9_-]{43}")  # deskapi_mcp.auth.MCP_TOKEN_RE
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
TOKEN_PREFIX = "dev-"


class DevHttpError(Exception):
    """A failure with a message for the developer (never containing a token)."""


@dataclass
class Config:
    repo: Path
    deskapi_dir: Path
    tokens_file: Path
    deskapi_url: str
    port: int
    name: str
    state_dir: Path
    health_timeout: float

    @property
    def registry_dir(self) -> Path:
        return self.state_dir / "registry"

    @property
    def registry(self) -> Path:
        return self.registry_dir / "mcp_tokens.json"  # the name compose mounts

    @property
    def run_dir(self) -> Path:
        return self.state_dir / "run"

    @property
    def pid_file(self) -> Path:
        return self.run_dir / "server.pid"

    @property
    def log_file(self) -> Path:
        return self.run_dir / "server.log"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    def headers_file(self, name: str) -> Path:
        return self.state_dir / "claude" / f"{name}.json"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"


def load_config(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    deskapi_dir = Path(env.get("DESKAPI_DIR") or REPO.parent / "deskapi").resolve()
    tokens_file = Path(env.get("DESKAPI_TOKENS_FILE") or deskapi_dir / ".local" / "tokens.json")
    try:
        port = int(env.get("MCP_PORT") or 8765)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise DevHttpError("MCP_PORT must be a number from 1 to 65535.") from None
    name = env.get("MCP_DEV_NAME") or "deskapi-http"
    if not NAME_RE.fullmatch(name):
        raise DevHttpError("MCP_DEV_NAME must be 1-64 letters, digits, '-' or '_'.")
    try:
        timeout = float(env.get("DEV_HTTP_HEALTH_TIMEOUT") or 60)
    except ValueError:
        raise DevHttpError("DEV_HTTP_HEALTH_TIMEOUT must be a number of seconds.") from None
    return Config(
        repo=REPO,
        deskapi_dir=deskapi_dir,
        tokens_file=tokens_file,
        deskapi_url=(env.get("DESKAPI_URL") or "http://127.0.0.1:8010").rstrip("/"),
        port=port,
        name=name,
        state_dir=Path(env.get("DEV_HTTP_DIR") or REPO / ".local" / "dev-http").resolve(),
        health_timeout=timeout,
    )


def say(message: str) -> None:
    print(message, flush=True)


def rel(path: Path, base: Path) -> str:
    try:
        relative = os.path.relpath(path, base)
    except ValueError:
        return str(path)
    return str(path) if relative.startswith("../..") else relative


# --- steps -----------------------------------------------------------------------------------


def seed_token(cfg: Config, role: str) -> tuple[str, str]:
    """(email, dk_ token) of the first seed user with `role`."""
    if role not in ROLES:
        raise DevHttpError(f"unknown ROLE {role!r}: use one of {', '.join(ROLES)}.")
    hint = (
        f"Create it in {rel(cfg.deskapi_dir, cfg.repo)}: `make reseed` (seed users and "
        "tokens), or `make create-token EMAIL=... NAME=...`; or set DESKAPI_TOKENS_FILE."
    )
    try:
        data = json.loads(cfg.tokens_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise DevHttpError(f"DeskAPI tokens file not found ({cfg.tokens_file}). {hint}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DevHttpError(
            f"cannot read the DeskAPI tokens file ({type(exc).__name__}). {hint}"
        ) from None
    users = data.get("users") if isinstance(data, dict) else None
    for user in users if isinstance(users, list) else []:
        if isinstance(user, dict) and user.get("role") == role:
            token = user.get("token")
            if not isinstance(token, str) or not DK_RE.fullmatch(token):
                raise DevHttpError(f"the {role} seed token has the wrong format. {hint}")
            return str(user.get("email", "?")), token
    raise DevHttpError(f"no {role} user in the DeskAPI tokens file. {hint}")


def require_tools(docker: bool) -> None:
    needed = ["uv", "claude"] + (["docker"] if docker else [])
    missing = [t for t in needed if shutil.which(t) is None]
    if missing:
        raise DevHttpError(f"not on PATH: {', '.join(missing)}. Install it or fix PATH.")
    if docker and os.getuid() == 0:
        raise DevHttpError("refusing to run the container as root (uid 0): use your user.")


def check_deskapi(cfg: Config) -> None:
    try:
        with urllib.request.urlopen(f"{cfg.deskapi_url}/health", timeout=3) as resp:
            if resp.status == 200:
                return
    except (urllib.error.URLError, OSError, ValueError):
        pass
    raise DevHttpError(
        f"DeskAPI is not reachable at {cfg.deskapi_url} (GET /health). Start it with "
        f"`make up` in {rel(cfg.deskapi_dir, cfg.repo)}, or set DESKAPI_URL."
    )


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def run(
    cmd: list[str],
    *,
    cwd: Path,
    stdin: str | None = None,
    env: dict | None = None,
    timeout: float = 120,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise DevHttpError(f"`{' '.join(cmd[:3])}` timed out after {timeout:.0f} s.") from None
    except FileNotFoundError:
        where = "" if cwd.is_dir() else f" (folder {cwd} not found)"
        raise DevHttpError(f"cannot run `{cmd[0]}`{where}: is it on PATH?") from None


def tokens_cli(cfg: Config, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "DESKAPI_URL": cfg.deskapi_url}
    cmd = [
        "uv",
        "run",
        "--directory",
        str(cfg.repo),
        "deskapi-mcp",
        "tokens",
        "--file",
        str(cfg.registry),
        *args,
    ]
    return run(cmd, cwd=cfg.repo, stdin=stdin, env=env)


def parse_list(text: str) -> list[tuple[str, str, bool]]:
    """(id, name, active) per row of `deskapi-mcp tokens list`."""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].startswith("tok_"):
            rows.append((parts[0], parts[1], parts[3] == "active"))
    return rows


def active_dev_tokens(cfg: Config) -> list[tuple[str, str]]:
    if not cfg.registry.exists():
        return []
    res = tokens_cli(cfg, "list")
    if res.returncode != 0:
        raise DevHttpError(f"`tokens list` failed: {res.stderr.strip()}")
    return [
        (i, n) for i, n, active in parse_list(res.stdout) if active and n.startswith(TOKEN_PREFIX)
    ]


def revoke(cfg: Config, token_id: str) -> None:
    res = tokens_cli(cfg, "revoke", "--id", token_id)
    if res.returncode != 0:
        raise DevHttpError(f"`tokens revoke --id {token_id}` failed: {res.stderr.strip()}")


def revoke_dev_tokens(cfg: Config) -> list[str]:
    done = []
    for token_id, name in active_dev_tokens(cfg):
        revoke(cfg, token_id)
        done.append(f"{name} ({token_id})")
    return done


def issue_token(cfg: Config, role: str, dk: str) -> tuple[str, str]:
    """(token id, mcp_ token). The seed goes in on stdin; stdout holds only the token."""
    private_dir(cfg.state_dir)
    private_dir(cfg.registry_dir)
    name = f"{TOKEN_PREFIX}{role}"
    res = tokens_cli(cfg, "add", "--name", name, "--deskapi-token-file", "-", stdin=dk + "\n")
    if res.returncode != 0:
        # The CLI writes only messages without secrets to stderr.
        raise DevHttpError(f"`tokens add` failed: {res.stderr.strip() or res.returncode}")
    found = [ln.strip() for ln in res.stdout.splitlines() if MCP_RE.fullmatch(ln.strip())]
    ids = [i for i, n in active_dev_tokens(cfg) if n == name]
    if len(found) != 1:
        for token_id in ids:  # the CLI did add it: do not leave it active
            revoke(cfg, token_id)
        raise DevHttpError("`tokens add` printed no mcp_ token (unexpected output).")
    if len(ids) != 1:
        raise DevHttpError(f"`tokens add` succeeded but {name} is not in `tokens list`.")
    return ids[0], found[0]


def write_headers(cfg: Config, token: str) -> Path:
    path = cfg.headers_file(cfg.name)
    private_dir(path.parent)
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"Authorization": f"Bearer {token}"}, fh)
    return path


def compose_env(cfg: Config) -> dict[str, str]:
    return {
        **os.environ,
        "MCP_UID": str(os.getuid()),
        "MCP_GID": str(os.getgid()),
        "MCP_TOKENS_DIR": str(cfg.registry_dir),
        "MCP_HOST_PORT": str(cfg.port),
    }


def docker_up(cfg: Config) -> None:
    res = run(
        ["docker", "compose", "up", "-d", "--build", "--wait"],
        cwd=cfg.repo,
        env=compose_env(cfg),
        timeout=600,
    )
    if res.returncode != 0:
        tail = "\n".join(res.stderr.strip().splitlines()[-5:])
        raise DevHttpError(f"`docker compose up` failed:\n{tail}")


def docker_down(cfg: Config) -> None:
    res = run(["docker", "compose", "down"], cwd=cfg.repo, env=compose_env(cfg), timeout=120)
    if res.returncode != 0:
        raise DevHttpError(f"`docker compose down` failed: {res.stderr.strip()}")


def local_up(cfg: Config) -> int:
    private_dir(cfg.run_dir)
    env = {k: v for k, v in os.environ.items() if k != "DESKAPI_TOKEN"}
    env.update(
        MCP_TOKENS_FILE=str(cfg.registry),
        MCP_HOST="127.0.0.1",
        MCP_PORT=str(cfg.port),
        DESKAPI_URL=cfg.deskapi_url,
    )
    fd = os.open(cfg.log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as log:
        proc = subprocess.Popen(
            [
                "uv",
                "run",
                "--directory",
                str(cfg.repo),
                "deskapi-mcp",
                "--transport",
                "http",
                "--port",
                str(cfg.port),
            ],
            cwd=cfg.repo,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    cfg.pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
    return proc.pid


def _is_our_server(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    out = subprocess.run(
        ["/bin/ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout
    return "deskapi-mcp" in out and "--transport http" in out


def local_down(cfg: Config, pid: int) -> bool:
    stopped = False
    if _is_our_server(pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGTERM)  # its own session: uv and the server
        for _ in range(50):
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            if not _is_our_server(pid):
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
        stopped = True
    with contextlib.suppress(FileNotFoundError):
        cfg.pid_file.unlink()
    return stopped


def wait_healthy(cfg: Config, pid: int | None = None) -> None:
    deadline = time.monotonic() + cfg.health_timeout
    url = f"http://127.0.0.1:{cfg.port}/healthz"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200 and json.loads(resp.read()).get("status") == "ok":
                    return
        except (urllib.error.URLError, OSError, ValueError):
            pass
        if pid is not None and not _is_our_server(pid):
            raise DevHttpError(
                f"the server exited during startup; see {rel(cfg.log_file, cfg.repo)}."
            )
        if time.monotonic() >= deadline:
            raise DevHttpError(f"{url} did not answer ok within {cfg.health_timeout:g} s.")
        time.sleep(0.2)


def check_log(cfg: Config, secrets_: list[str]) -> None:
    try:
        text = cfg.log_file.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return
    if any(s in text for s in secrets_) or DK_RE.search(text) or MCP_RE.search(text):
        cfg.log_file.unlink(missing_ok=True)
        raise DevHttpError(
            f"a token-shaped value was in {rel(cfg.log_file, cfg.repo)}, so it was deleted; "
            "this is a bug in the server's logging."
        )


def claude_remove(cfg: Config, name: str) -> bool:
    res = run(["claude", "mcp", "remove", name, "-s", "local"], cwd=cfg.deskapi_dir)
    if res.returncode == 0:
        return True
    if "No MCP server" in res.stdout + res.stderr:
        return False
    raise DevHttpError(f"`claude mcp remove {name}` failed: {res.stderr.strip()}")


def claude_add(cfg: Config, headers: Path) -> None:
    config = {
        "type": "http",
        "url": cfg.url,
        # No secret here: the helper prints the header from a 0600 file at connect time.
        "headersHelper": f"cat {shlex.quote(str(headers))}",
    }
    res = run(
        ["claude", "mcp", "add-json", cfg.name, json.dumps(config), "-s", "local"],
        cwd=cfg.deskapi_dir,
    )
    if res.returncode != 0:
        raise DevHttpError(f"`claude mcp add-json {cfg.name}` failed: {res.stderr.strip()}")


# --- state -----------------------------------------------------------------------------------


def read_state(cfg: Config) -> dict:
    try:
        state = json.loads(cfg.state_file.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def write_state(cfg: Config, state: dict) -> None:
    private_dir(cfg.state_dir)
    cfg.state_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def stop_recorded(cfg: Config, state: dict) -> list[str]:
    """Stop the server a previous run started (only that one)."""
    done = []
    if state.get("mode") == "docker":
        docker_down(cfg)
        done.append("stopped the deskapi-mcp container")
    elif (
        state.get("mode") == "local"
        and isinstance(state.get("pid"), int)
        and local_down(cfg, state["pid"])
    ):
        done.append(f"stopped the local server (pid {state['pid']})")
    return done


def teardown(cfg: Config, names: list[str]) -> list[str]:
    state = read_state(cfg)
    done = []
    for name in dict.fromkeys([*names, *([state["name"]] if state.get("name") else [])]):
        if not NAME_RE.fullmatch(str(name)):
            continue
        if cfg.deskapi_dir.is_dir() and claude_remove(cfg, name):
            done.append(
                f"removed {name} from Claude Code (local scope, {rel(cfg.deskapi_dir, cfg.repo)})"
            )
        with contextlib.suppress(FileNotFoundError):
            cfg.headers_file(name).unlink()
    done += stop_recorded(cfg, state)
    done += [f"revoked {t}" for t in revoke_dev_tokens(cfg)]
    with contextlib.suppress(FileNotFoundError):
        cfg.state_file.unlink()
    return done


# --- commands --------------------------------------------------------------------------------


def up(cfg: Config, role: str, docker: bool) -> None:
    email, dk = seed_token(cfg, role)
    require_tools(docker)
    check_deskapi(cfg)
    if not cfg.deskapi_dir.is_dir():
        raise DevHttpError(f"DeskAPI folder not found: {cfg.deskapi_dir} (set DESKAPI_DIR).")

    for line in teardown(cfg, [cfg.name]):  # the previous run: switch cleanly
        say(f"dev-http: previous run: {line}")
    if port_busy(cfg.port):
        raise DevHttpError(
            f"port {cfg.port} is in use (a deskapi-mcp started with `make docker-up` or "
            "by hand?). Stop it (`make docker-down`) or set MCP_PORT."
        )

    undo: list[tuple[str, Callable[[], object]]] = []
    secrets_ = [dk]
    try:
        token_id, token = issue_token(cfg, role, dk)
        secrets_.append(token)
        undo.append(("revoke the token", lambda: revoke(cfg, token_id)))
        headers = write_headers(cfg, token)
        undo.append(("delete the header file", lambda: headers.unlink(missing_ok=True)))
        if docker:
            undo.append(("stop the container", lambda: docker_down(cfg)))
            docker_up(cfg)
            wait_healthy(cfg)
            state = {"mode": "docker"}
        else:
            pid = local_up(cfg)
            undo.append(("stop the local server", lambda: local_down(cfg, pid)))
            wait_healthy(cfg, pid)
            check_log(cfg, secrets_)
            state = {"mode": "local", "pid": pid}
        claude_remove(cfg, cfg.name)
        undo.append(("unregister from Claude Code", lambda: claude_remove(cfg, cfg.name)))
        claude_add(cfg, headers)
        write_state(
            cfg, {**state, "name": cfg.name, "role": role, "port": cfg.port, "token_id": token_id}
        )
    except BaseException as exc:
        for what, step in reversed(undo):
            try:
                step()
            except Exception:  # noqa: BLE001 - keep rolling back
                say(f"dev-http: rollback: could not {what}; run `make dev-http-down`.")
        if isinstance(exc, DevHttpError):
            raise DevHttpError(f"{exc} Rolled back.") from None
        raise

    mode = (
        "Docker (compose service deskapi-mcp)"
        if docker
        else f"local process (pid {state.get('pid')}, log {rel(cfg.log_file, cfg.repo)})"
    )
    say(
        "\n".join(
            [
                "dev-http: ready.",
                f"  role:         {role} (seed user {email}, MCP token dev-{role} {token_id})",
                f"  server:       {mode}",
                f"  URL:          {cfg.url}",
                f"  Claude Code:  {cfg.name}, local scope in {rel(cfg.deskapi_dir, cfg.repo)}; "
                f"the bearer comes from {rel(headers, cfg.repo)} (0600) via headersHelper",
                "Next:",
                f"  - open a new chat in {rel(cfg.deskapi_dir, cfg.repo)} (`claude`); /mcp shows "
                f"{cfg.name} with {cfg.url}",
                "  - make dev-http-down to clean up",
            ]
        )
    )


def down(cfg: Config) -> None:
    if not cfg.deskapi_dir.is_dir():
        say(f"dev-http: DeskAPI folder {cfg.deskapi_dir} not found: Claude Code left alone.")
    done = teardown(cfg, [cfg.name])
    if done:
        say("\n".join(f"dev-http: {line}" for line in done))
    else:
        say("dev-http: nothing to clean up (no entry, no recorded server, no active dev token).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dev_http", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p_up = sub.add_parser("up")
    p_up.add_argument("--role", default="support")
    p_up.add_argument("--docker", default="1", choices=["0", "1"])
    sub.add_parser("down")
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
        if args.command == "up":
            up(cfg, args.role or "support", args.docker == "1")
        else:
            down(cfg)
    except DevHttpError as exc:
        print(f"dev-http: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
