"""Try the Streamable HTTP transport from Claude Code in one command.

    uv run python scripts/dev_http.py up [--role support|analyst|manager] [--docker 1|0]
    uv run python scripts/dev_http.py down

`make dev-http ROLE=...` and `make dev-http-down` call this. `up`:

1. reads the role's seed `dk_` token from DeskAPI's `.local/tokens.json`
   (`DESKAPI_TOKENS_FILE`), never printing it;
2. issues an `mcp_` token named `dev-<role>` in the dev registry
   (`.local/dev-http/registry/mcp_tokens.json`), the seed going in on stdin;
3. starts the server: with `--docker 1` (the default) `docker-compose.dev.yml`, the compose
   service as its own project and service `deskapi-mcp-dev` (its only DNS name on DeskAPI's
   network), with `MCP_TOKENS_DIR` set to the dev registry directory; with `--docker 0` a
   local `deskapi-mcp --transport http` (pid and log in `.local/dev-http/run/`). Then waits
   for `/healthz` and checks the server's output for token-shaped values;
4. registers it in Claude Code at local scope for the DeskAPI folder, as `deskapi-http`
   (`MCP_DEV_NAME`), with a `headersHelper` that prints the bearer header from a 0600 file
   (`.local/dev-http/claude/<name>.json`). The token is never on a command line and never in
   `~/.claude.json`.

A run first undoes the previous run, so a second `up` switches roles. A failure (or SIGINT,
SIGTERM, SIGHUP) after the token is issued revokes it and stops what was started. An entry
of that name that this script did not create is never removed (unless FORCE=1 on `up`), and
the `deskapi-mcp` compose project of `make docker-up` is never touched. `down` unregisters
our entry, stops our server, revokes every `dev-*` token and deletes the header files; each
step runs even if another fails, and it is safe to run twice.

Settings (environment): DESKAPI_DIR (default ../deskapi), DESKAPI_TOKENS_FILE,
DESKAPI_URL (default http://127.0.0.1:8010), MCP_PORT (8765), MCP_DEV_NAME (deskapi-http;
must start with deskapi- or deskapi_, the names DeskAPI's guard hook covers),
FORCE (1 = replace a foreign entry), DEV_HTTP_DIR (.local/dev-http),
DEV_HTTP_HEALTH_TIMEOUT (seconds, 60), CLAUDE_CONFIG_DIR (where Claude Code keeps
`.claude.json`; read only, to tell our entry from a foreign one).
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
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

ROLES = ("support", "analyst", "manager")
REPO = Path(__file__).resolve().parents[1]
DK_RE = re.compile(r"dk_[A-Za-z0-9_-]{43}")  # deskapi_mcp.config.TOKEN_RE
MCP_RE = re.compile(r"mcp_[A-Za-z0-9_-]{43}")  # deskapi_mcp.auth.MCP_TOKEN_RE
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# Names the DeskAPI guard hook matches (mcp__deskapi[-_]<suffix>__<write tool>).
DEV_NAME_RE = re.compile(r"deskapi[-_][A-Za-z0-9_-]{1,56}")
ADDED_RE = re.compile(r"Added token (tok_[0-9a-f]+) \(([^)]*)\)")
TOKEN_PREFIX = "dev-"
DEV_PROJECT = "deskapi-mcp-dev"  # never `deskapi-mcp`, the project of `make docker-up`
USER_PROJECT = "deskapi-mcp"
DEV_COMPOSE = "docker-compose.dev.yml"  # the service renamed deskapi-mcp-dev (its DNS name)
DEV_SERVICE = "deskapi-mcp-dev"
DEV_ALIAS = "deskapi-mcp-dev"  # network alias on deskapi_default; `deskapi-mcp` is the user's


class DevHttpError(Exception):
    """A failure with a message for the developer (never containing a token)."""


class Interrupted(BaseException):  # noqa: N818 - like KeyboardInterrupt
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


@dataclass
class Config:
    repo: Path
    deskapi_dir: Path
    tokens_file: Path
    tokens_file_set: bool
    deskapi_url: str
    port: int
    name: str
    force: bool
    state_dir: Path
    health_timeout: float
    claude_config: Path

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
    tokens_set = bool(env.get("DESKAPI_TOKENS_FILE"))
    tokens_file = Path(env.get("DESKAPI_TOKENS_FILE") or deskapi_dir / ".local" / "tokens.json")
    try:
        port = int(env.get("MCP_PORT") or 8765)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise DevHttpError("MCP_PORT must be a number from 1 to 65535.") from None
    name = env.get("MCP_DEV_NAME") or "deskapi-http"
    if not DEV_NAME_RE.fullmatch(name):
        raise DevHttpError(
            "MCP_DEV_NAME must start with deskapi- or deskapi_ and use only letters, digits, "
            "'-' or '_' (64 at most), so the DeskAPI guard hook covers its write tools."
        )
    try:
        timeout = float(env.get("DEV_HTTP_HEALTH_TIMEOUT") or 60)
    except ValueError:
        raise DevHttpError("DEV_HTTP_HEALTH_TIMEOUT must be a number of seconds.") from None
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    claude_config = (
        Path(config_dir) / ".claude.json" if config_dir else Path.home() / ".claude.json"
    )
    return Config(
        repo=REPO,
        deskapi_dir=deskapi_dir,
        tokens_file=tokens_file,
        tokens_file_set=tokens_set,
        deskapi_url=(env.get("DESKAPI_URL") or "http://127.0.0.1:8010").rstrip("/"),
        port=port,
        name=name,
        force=env.get("FORCE") == "1",
        state_dir=Path(env.get("DEV_HTTP_DIR") or REPO / ".local" / "dev-http").resolve(),
        health_timeout=timeout,
        claude_config=claude_config,
    )


def say(message: str) -> None:
    print(message, flush=True)


def rel(path: Path, base: Path) -> str:
    try:
        relative = os.path.relpath(path, base)
    except ValueError:
        return str(path)
    return str(path) if relative.startswith("../..") else relative


# --- checks before anything changes ----------------------------------------------------------


def check_deskapi_dir(cfg: Config) -> None:
    if not cfg.deskapi_dir.is_dir():
        raise DevHttpError(
            f"DeskAPI folder not found: {cfg.deskapi_dir}. Clone it next to this repo or set "
            "DESKAPI_DIR."
        )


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


# --- tokens ----------------------------------------------------------------------------------


def tokens_cli(cfg: Config, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "DESKAPI_URL": cfg.deskapi_url}
    cmd = [
        "uv", "run", "--directory", str(cfg.repo), "deskapi-mcp", "tokens",
        "--file", str(cfg.registry), *args,
    ]  # fmt: skip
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


def revoke(cfg: Config, *, token_id: str | None = None, name: str | None = None) -> None:
    which = ["--id", token_id] if token_id else ["--name", str(name)]
    res = tokens_cli(cfg, "revoke", *which)
    if res.returncode != 0:
        raise DevHttpError(f"`tokens revoke {' '.join(which)}` failed: {res.stderr.strip()}")


def issue_token(cfg: Config, role: str, dk: str) -> tuple[str, str]:
    """(token id, mcp_ token). The seed goes in on stdin; stdout holds only the token, stderr
    says `Added token tok_... (name)`."""
    private_dir(cfg.state_dir)
    private_dir(cfg.registry_dir)
    name = f"{TOKEN_PREFIX}{role}"
    res = tokens_cli(cfg, "add", "--name", name, "--deskapi-token-file", "-", stdin=dk + "\n")
    if res.returncode != 0:
        # The CLI writes only messages without secrets to stderr.
        raise DevHttpError(f"`tokens add` failed: {res.stderr.strip() or res.returncode}")
    found = [ln.strip() for ln in res.stdout.splitlines() if MCP_RE.fullmatch(ln.strip())]
    added = [m.group(1) for m in ADDED_RE.finditer(res.stderr) if m.group(2) == name]
    if len(found) != 1 or len(added) != 1:
        # The CLI did add it: never leave it active (by id when known, else by name).
        with contextlib.suppress(DevHttpError):
            if len(added) == 1:
                revoke(cfg, token_id=added[0])
            else:
                revoke(cfg, name=name)
        what = "no mcp_ token" if len(found) != 1 else "no `Added token tok_...` line"
        raise DevHttpError(f"`tokens add` printed {what} (unexpected output); revoked it.")
    return added[0], found[0]


def write_headers(cfg: Config, token: str) -> Path:
    path = cfg.headers_file(cfg.name)
    private_dir(path.parent)
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"Authorization": f"Bearer {token}"}, fh)
    return path


def check_text(cfg: Config, text: str, secrets_: list[str], where: str) -> None:
    """A token in a server log is a server bug; a seed token there must be rotated."""
    dk_hit = DK_RE.search(text) is not None or any(
        s in text for s in secrets_ if s.startswith("dk_")
    )
    mcp_hit = MCP_RE.search(text) is not None or any(
        s in text for s in secrets_ if s.startswith("mcp_")
    )
    if not (dk_hit or mcp_hit):
        return
    message = f"a token-shaped value is in {where}; this is a bug in the server's logging."
    if dk_hit:
        message += (
            " A DeskAPI dk_ token may be exposed: rotate it (`make revoke-token` and "
            f"`make create-token`, or `make reseed`, in {rel(cfg.deskapi_dir, cfg.repo)})."
        )
    raise DevHttpError(message)


# --- docker ----------------------------------------------------------------------------------


def compose_env(cfg: Config) -> dict[str, str]:
    return {
        **os.environ,
        "MCP_UID": str(os.getuid()),
        "MCP_GID": str(os.getgid()),
        "MCP_TOKENS_DIR": str(cfg.registry_dir),
        "MCP_HOST_PORT": str(cfg.port),
        "MCP_NETWORK_ALIAS": DEV_ALIAS,
    }


def compose(cfg: Config, project: str, *args: str, timeout: float = 120):
    return run(
        ["docker", "compose", "-f", DEV_COMPOSE, "-p", project, *args],
        cwd=cfg.repo,
        env=compose_env(cfg),
        timeout=timeout,
    )


def project_running(cfg: Config, project: str) -> bool:
    res = run(
        ["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}"],
        cwd=cfg.repo,
    )
    if res.returncode != 0:
        raise DevHttpError(f"`docker ps` failed: {res.stderr.strip()}")
    return bool(res.stdout.strip())


def docker_up(cfg: Config) -> None:
    res = compose(cfg, DEV_PROJECT, "up", "-d", "--build", "--wait", timeout=600)
    if res.returncode != 0:
        tail = "\n".join(res.stderr.strip().splitlines()[-5:])
        raise DevHttpError(f"`docker compose up` failed:\n{tail}")


def docker_down(cfg: Config, project: str = DEV_PROJECT) -> None:
    if project == USER_PROJECT:  # never, whatever a state file says
        raise DevHttpError("refusing to stop the deskapi-mcp project of `make docker-up`.")
    res = compose(cfg, project, "down")
    if res.returncode != 0:
        raise DevHttpError(f"`docker compose -p {project} down` failed: {res.stderr.strip()}")


def docker_logs(cfg: Config) -> str:
    res = compose(cfg, DEV_PROJECT, "logs", "--no-color", DEV_SERVICE)
    if res.returncode != 0:
        raise DevHttpError(
            "could not read the container log for the token check (`docker compose logs` "
            f"failed: {res.stderr.strip()[-200:]})."
        )
    return res.stdout + res.stderr


# --- the local process -----------------------------------------------------------------------


def _ps(*args: str) -> str:
    return subprocess.run(
        ["/bin/ps", *args], capture_output=True, text=True, check=False
    ).stdout.strip()


def lstart(pid: int) -> str:
    return _ps("-o", "lstart=", "-p", str(pid))


def group_members(pgid: int) -> list[tuple[int, str]]:
    members = []
    for line in _ps("-A", "-o", "pid=,pgid=,command=").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1] == str(pgid):
            members.append((int(parts[0]), parts[2]))
    return members


def _is_server_command(cfg: Config, command: str, port: int) -> bool:
    return "deskapi-mcp" in command and f"--port {port}" in command and str(cfg.repo) in command


def _reap(pid: int) -> None:
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)


def server_group_ok(cfg: Config, rec: dict) -> bool:
    """True if the recorded process group still is our server (and nothing else):
    leader (if alive) with pgid == pid and the same start time; every member running
    `deskapi-mcp ... --port <port>` from this repo."""
    pid, pgid, start, port = rec.get("pid"), rec.get("pgid"), rec.get("lstart"), rec.get("port")
    if not (isinstance(pid, int) and pid == pgid and isinstance(port, int) and start):
        return False
    _reap(pid)
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    members = [(p, c) for p, c in group_members(pgid) if "<defunct>" not in c]
    if not members or not all(_is_server_command(cfg, c, port) for _, c in members):
        return False
    leader_alive = any(p == pid for p, _ in members)
    if leader_alive:
        try:
            if os.getpgid(pid) != pid:
                return False
        except ProcessLookupError:
            return False
        if lstart(pid) != start:
            return False
    return True


def local_up(cfg: Config) -> tuple[dict, subprocess.Popen]:
    private_dir(cfg.run_dir)
    env = {k: v for k, v in os.environ.items() if k != "DESKAPI_TOKEN"}
    env.update(
        MCP_TOKENS_FILE=str(cfg.registry),
        MCP_HOST="127.0.0.1",
        MCP_PORT=str(cfg.port),
        DESKAPI_URL=cfg.deskapi_url,
    )
    fd = os.open(cfg.log_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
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
            ],  # fmt: skip
            cwd=cfg.repo,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # its own process group: pgid == pid
            preexec_fn=_unblock_signals,  # noqa: PLW1509 - single-threaded CLI
        )
    cfg.pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
    rec = {"pid": proc.pid, "pgid": proc.pid, "lstart": lstart(proc.pid), "port": cfg.port}
    return rec, proc


def stop_own(cfg: Config, proc: subprocess.Popen) -> None:
    """Rollback of the server this run started: `proc` is our unreaped child, so its pid
    (= its pgid) cannot have been reused, even before it has exec'd."""
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
        for _ in range(50):  # members that outlive the leader (uv's child)
            if not [m for m in group_members(proc.pid) if "<defunct>" not in m[1]]:
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
        break
    with contextlib.suppress(FileNotFoundError):
        cfg.pid_file.unlink()


def local_down(cfg: Config, rec: dict) -> bool:
    """Stop the recorded process group if it still is ours; never signal anything else."""
    stopped = False
    if server_group_ok(cfg, rec):
        pgid = rec["pgid"]
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGTERM)
        for _ in range(50):
            _reap(pgid)
            if not [m for m in group_members(pgid) if "<defunct>" not in m[1]]:
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
            _reap(pgid)
        stopped = True
    with contextlib.suppress(FileNotFoundError):
        cfg.pid_file.unlink()
    return stopped


def listener_pids(port: int) -> list[int] | None:
    """pids listening on 127.0.0.1:port per lsof, or None if lsof is not available."""
    lsof = shutil.which("lsof", path=f"{os.environ.get('PATH', '')}:/usr/sbin:/sbin")
    if lsof is None:
        return None
    out = subprocess.run(
        [lsof, "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return [int(p) for p in out.split() if p.isdigit()]


def check_listener_is_ours(cfg: Config, rec: dict) -> None:
    """The healthz answer must come from our process group, not from something that took
    the port between the free-port check and our bind."""
    pids = listener_pids(cfg.port)
    if pids is None:  # no lsof: our server must at least still be alive a moment later
        time.sleep(0.5)
        ok = server_group_ok(cfg, rec)
    else:
        groups = set()
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                groups.add(os.getpgid(pid))
        ok = bool(pids) and groups == {rec["pgid"]}
    if not ok:
        raise DevHttpError(
            f"port {cfg.port} answers, but not from the server this run started "
            "(another process took it)."
        )


def wait_healthy(cfg: Config, rec: dict | None = None) -> None:
    deadline = time.monotonic() + cfg.health_timeout
    url = f"http://127.0.0.1:{cfg.port}/healthz"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200 and json.loads(resp.read()).get("status") == "ok":
                    return
        except (urllib.error.URLError, OSError, ValueError):
            pass
        if rec is not None and not server_group_ok(cfg, rec):
            raise DevHttpError(
                f"the server exited during startup; see {rel(cfg.log_file, cfg.repo)}."
            )
        if time.monotonic() >= deadline:
            raise DevHttpError(f"{url} did not answer ok within {cfg.health_timeout:g} s.")
        time.sleep(0.2)


# --- Claude Code -----------------------------------------------------------------------------


def helper_command(headers: Path) -> str:
    return f"cat {shlex.quote(str(headers))}"


def claude_entry(cfg: Config, name: str) -> str:
    """'absent', 'ours' or 'foreign' for the local-scope entry `name` of the DeskAPI folder.

    `claude mcp get` does not show a headersHelper, so this reads Claude Code's config
    (`~/.claude.json`) without printing anything from it. Ours means: the helper is exactly
    `cat <our header file for name>`. Unreadable config counts as foreign."""
    try:
        data = json.loads(cfg.claude_config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "absent"
    except (OSError, UnicodeDecodeError, ValueError):
        return "foreign"
    if not isinstance(data, dict):
        return "foreign"
    projects = data.get("projects", {})
    if not isinstance(projects, dict):
        return "foreign"
    project = projects.get(str(cfg.deskapi_dir), {})
    if not isinstance(project, dict):
        return "foreign"
    servers = project.get("mcpServers", {})
    if not isinstance(servers, dict):
        return "foreign"
    if name not in servers:
        return "absent"
    entry = servers[name]
    helper = entry.get("headersHelper") if isinstance(entry, dict) else None
    return "ours" if helper == helper_command(cfg.headers_file(name)) else "foreign"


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
        "headersHelper": helper_command(headers),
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
    tmp = cfg.state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cfg.state_file)


SERVER_KEYS = ("mode", "project", "pid", "pgid", "lstart", "port")


def teardown(cfg: Config) -> tuple[list[str], list[str]]:
    """Undo a previous run. Every step runs even if another fails: (done, errors)."""
    state = read_state(cfg)
    done: list[str] = []
    errors: list[str] = []
    keep: dict = {}
    folder = rel(cfg.deskapi_dir, cfg.repo)

    names = [n for n in dict.fromkeys([state.get("name"), cfg.name]) if n]
    names = [n for n in names if isinstance(n, str) and NAME_RE.fullmatch(n)]
    if not cfg.deskapi_dir.is_dir():
        errors.append(f"DeskAPI folder {cfg.deskapi_dir} not found: Claude Code not checked.")
        keep["name"] = state.get("name")
    elif shutil.which("claude") is None:
        errors.append(f"`claude` is not on PATH: {', '.join(names)} not removed from Claude Code.")
        keep["name"] = state.get("name")
    else:
        for name in names:
            try:
                status = claude_entry(cfg, name)
            except Exception as exc:  # noqa: BLE001 - never skip stop and revoke
                errors.append(f"could not check the {name} entry ({type(exc).__name__}).")
                keep["name"] = name
                continue
            if status == "foreign":
                if name == state.get("name"):
                    done.append(f"left {name} in Claude Code alone (not created by dev-http)")
                continue
            if status == "ours":
                try:
                    claude_remove(cfg, name)
                    done.append(f"removed {name} from Claude Code (local scope, {folder})")
                except DevHttpError as exc:
                    errors.append(str(exc))
                    keep["name"] = name
    for name in names:
        with contextlib.suppress(FileNotFoundError):
            cfg.headers_file(name).unlink()

    try:
        if state.get("mode") == "docker":
            project = state.get("project") or DEV_PROJECT
            docker_down(cfg, project)
            done.append(f"stopped the {project} container")
        elif state.get("mode") == "local":
            if local_down(cfg, state):
                done.append(f"stopped the local server (pid {state.get('pid')})")
            else:
                done.append(
                    f"local server pid {state.get('pid')} is gone or not ours: not signalled"
                )
    except DevHttpError as exc:
        errors.append(str(exc))
        keep.update({k: state[k] for k in SERVER_KEYS if k in state})

    try:
        tokens = active_dev_tokens(cfg)
    except DevHttpError as exc:
        errors.append(str(exc))
        tokens = []
    for token_id, name in tokens:
        try:
            revoke(cfg, token_id=token_id)
            done.append(f"revoked {name} ({token_id})")
        except DevHttpError as exc:
            errors.append(str(exc))

    keep = {k: v for k, v in keep.items() if v}
    if keep:
        write_state(cfg, keep)
    else:
        with contextlib.suppress(FileNotFoundError):
            cfg.state_file.unlink()
    return done, errors


# --- commands --------------------------------------------------------------------------------


SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class SignalGuard:
    """SIGINT/SIGTERM/SIGHUP raise `Interrupted` while `up` runs, once: after the first
    signal, or once a rollback has started, further signals are ignored so the rollback
    finishes. `deferred()` blocks them around a step and the undo registration for it, so a
    signal cannot land between the two (it is delivered when the block ends)."""

    def __init__(self) -> None:
        self.rolling_back = False
        self._old: dict = {}

    def _handler(self, signum, _frame):
        if self.rolling_back:
            return
        self.rolling_back = True
        raise Interrupted(signum)

    def install(self) -> None:
        self._old = {s: signal.signal(s, self._handler) for s in SIGNALS}

    def restore(self) -> None:
        for s, h in self._old.items():
            signal.signal(s, h)

    @contextlib.contextmanager
    def deferred(self) -> Iterator[None]:
        signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)


def _unblock_signals() -> None:  # in the server child: do not inherit the blocked mask
    signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)


def up(cfg: Config, role: str, docker: bool) -> None:
    if not cfg.tokens_file_set:
        check_deskapi_dir(cfg)
    email, dk = seed_token(cfg, role)
    check_deskapi_dir(cfg)
    require_tools(docker)
    check_deskapi(cfg)
    if docker and project_running(cfg, USER_PROJECT):
        raise DevHttpError(
            f"the `{USER_PROJECT}` compose project (`make docker-up`) is running; dev-http "
            "uses its own project and port, so stop it first: `make docker-down`."
        )
    if claude_entry(cfg, cfg.name) == "foreign" and not cfg.force:
        raise DevHttpError(
            f"Claude Code already has a {cfg.name!r} entry in {cfg.deskapi_dir} that dev-http "
            "did not create. Remove it (`claude mcp remove ... -s local` there), pick another "
            "MCP_DEV_NAME, or run with FORCE=1 to replace it."
        )

    done, errors = teardown(cfg)  # the previous run: switch cleanly
    for line in done:
        say(f"dev-http: previous run: {line}")
    if errors:
        raise DevHttpError("could not undo the previous run:\n  " + "\n  ".join(errors))
    if cfg.force and claude_entry(cfg, cfg.name) == "foreign":
        claude_remove(cfg, cfg.name)
        say(f"dev-http: FORCE=1: removed the existing {cfg.name} entry from Claude Code.")
    if port_busy(cfg.port):
        raise DevHttpError(
            f"port {cfg.port} is in use (a deskapi-mcp started by hand?). Stop it or set MCP_PORT."
        )

    undo: list[tuple[str, Callable[[], object]]] = []
    secrets_ = [dk]
    state: dict = {"role": role}
    guard = SignalGuard()
    guard.install()
    try:
        try:
            with guard.deferred():
                token_id, token = issue_token(cfg, role, dk)
                secrets_.append(token)
                state["token_id"] = token_id
                undo.append(("revoke the token", lambda: revoke(cfg, token_id=token_id)))
                headers = write_headers(cfg, token)
                undo.append(("delete the header file", lambda: headers.unlink(missing_ok=True)))
            if docker:
                with guard.deferred():
                    state.update(mode="docker", project=DEV_PROJECT, port=cfg.port)
                    write_state(cfg, state)
                    undo.append(("stop the container", lambda: docker_down(cfg)))
                docker_up(cfg)
                wait_healthy(cfg)
                check_text(cfg, docker_logs(cfg), secrets_, "the container log")
            else:
                with guard.deferred():  # Popen, its record and its undo: one step
                    rec, proc = local_up(cfg)
                    state.update(mode="local", **rec)
                    undo.append(("stop the local server", lambda: stop_own(cfg, proc)))
                    write_state(cfg, state)
                wait_healthy(cfg, rec)
                check_listener_is_ours(cfg, rec)
                try:
                    log = cfg.log_file.read_text(encoding="utf-8", errors="replace")
                except FileNotFoundError:
                    log = ""
                try:
                    check_text(cfg, log, secrets_, rel(cfg.log_file, cfg.repo))
                except DevHttpError:
                    cfg.log_file.unlink(missing_ok=True)
                    raise
            with guard.deferred():
                state["name"] = cfg.name  # before touching Claude Code, so down finds it
                write_state(cfg, state)
                claude_remove(cfg, cfg.name)
                undo.append(("unregister from Claude Code", lambda: claude_remove(cfg, cfg.name)))
                claude_add(cfg, headers)
        except BaseException as exc:
            guard.rolling_back = True  # later signals are ignored until the rollback is done
            failed = []
            for what, step in reversed(undo):
                try:
                    step()
                except Exception:  # noqa: BLE001 - keep rolling back
                    failed.append(what)
            if failed:
                say(f"dev-http: rollback: could not {', '.join(failed)}; run `make dev-http-down`.")
            else:
                with contextlib.suppress(FileNotFoundError):
                    cfg.state_file.unlink()
            if isinstance(exc, DevHttpError):
                raise DevHttpError(f"{exc} Rolled back.") from None
            raise
    finally:
        guard.restore()

    mode = (
        f"Docker (compose project {DEV_PROJECT}, alias {DEV_ALIAS})"
        if docker
        else f"local process (pid {state.get('pid')}, log {rel(cfg.log_file, cfg.repo)})"
    )
    folder = rel(cfg.deskapi_dir, cfg.repo)
    say(
        "\n".join(
            [
                "dev-http: ready.",
                f"  role:         {role} (seed user {email}, MCP token dev-{role} {token_id})",
                f"  server:       {mode}",
                f"  URL:          {cfg.url}",
                f"  Claude Code:  {cfg.name}, local scope in {folder}; the bearer comes from "
                f"{rel(headers, cfg.repo)} (0600) via headersHelper",
                "Next:",
                f"  - open a new chat in {folder} (`claude`); /mcp shows {cfg.name} with {cfg.url}",
                "  - make dev-http-down to clean up",
            ]
        )
    )


def down(cfg: Config) -> int:
    done, errors = teardown(cfg)
    for line in done:
        say(f"dev-http: {line}")
    if not done and not errors:
        say("dev-http: nothing to clean up (no entry of ours, no recorded server, no dev token).")
    if errors:
        print(
            "dev-http: some steps failed (the others ran):\n  " + "\n  ".join(errors),
            file=sys.stderr,
            flush=True,
        )
        return 1
    return 0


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
            return 0
        return down(cfg)
    except DevHttpError as exc:
        print(f"dev-http: {exc}", file=sys.stderr, flush=True)
        return 1
    except Interrupted as exc:
        print(f"dev-http: stopped by signal {exc.signum}; rolled back.", file=sys.stderr)
        return 128 + exc.signum
    except KeyboardInterrupt:
        print("dev-http: interrupted; rolled back.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
