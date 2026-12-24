"""`scripts/dev_http.py` (`make dev-http` / `make dev-http-down`) against fake `claude`,
`docker` and `uv` executables (`devhttp_fakes.py`) and a fake DeskAPI `/health`.

All tokens are fake and built at runtime. The state folder has a space in its path, so
every test also covers quoting of the headersHelper command.
"""

import contextlib
import http.server
import importlib.util
import json
import os
import shlex
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parents[1] / "scripts" / "dev_http.py"
FAKES = HERE / "devhttp_fakes.py"
ROLES = ("support", "analyst", "manager")
DEV = "deskapi-mcp-dev"


def load_module():
    spec = importlib.util.spec_from_file_location("dev_http", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["dev_http"] = module
    spec.loader.exec_module(module)
    return module


dev_http = load_module()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_server(port: int, path: str, body: bytes = b'{"status": "ok"}'):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            ok = self.path == path
            self.send_response(200 if ok else 404)
            self.send_header("Content-Length", str(len(body) if ok else 0))
            self.end_headers()
            if ok:
                self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def deskapi_health():
    server = http_server(0, "/health", b"{}")
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout
    return bool(out.strip()) and not out.strip().startswith("Z")


class Env:
    def __init__(self, root: Path):
        self.root = root
        self.bin = root / "bin"
        self.fake = root / "fake"
        self.home = root / "claude-home"
        self.deskapi = (root / "deskapi").resolve()
        self.state = (root / "state dir").resolve()  # a space on purpose
        self.seeds = {r: "dk_" + r[0] * 43 for r in ROLES}  # fake, right format
        self.port = free_port()

    @property
    def registry(self) -> Path:
        return self.state / "registry" / "mcp_tokens.json"

    def headers(self, name="deskapi-http") -> Path:
        return self.state / "claude" / f"{name}.json"

    def state_json(self) -> dict:
        path = self.state / "state.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def entries(self) -> list[dict]:
        return json.loads(self.registry.read_text()) if self.registry.exists() else []

    def active(self) -> list[dict]:
        return [e for e in self.entries() if not e["revoked"]]

    def calls(self, prog: str | None = None) -> list[dict]:
        path = self.fake / "calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        calls = [json.loads(ln) for ln in lines]
        return [c for c in calls if prog is None or c["prog"] == prog]

    def clear_calls(self) -> None:
        (self.fake / "calls.jsonl").unlink(missing_ok=True)

    @property
    def claude_config(self) -> Path:
        return self.home / ".claude.json"

    def claude_db(self) -> dict:
        return json.loads(self.claude_config.read_text()) if self.claude_config.exists() else {}

    def servers(self) -> dict:
        project = self.claude_db().get("projects", {}).get(str(self.deskapi), {})
        return project.get("mcpServers", {})

    def set_entry(self, name: str, config: dict) -> None:
        db = self.claude_db()
        project = db.setdefault("projects", {}).setdefault(str(self.deskapi), {})
        project.setdefault("mcpServers", {})[name] = config
        self.claude_config.write_text(json.dumps(db))

    def projects(self) -> dict:
        path = self.fake / "docker.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def docker_running(self, project=DEV) -> bool:
        return project in self.projects()

    def secrets(self) -> list[str]:
        return [*self.seeds.values(), *(e["token"] for e in self.entries())]

    def assert_no_secret_anywhere(self, *texts: str) -> None:
        haystacks = list(texts)
        haystacks.append((self.fake / "calls.jsonl").read_text() if self.calls() else "")
        haystacks.append(json.dumps(self.claude_db()))
        for p in self.state.rglob("*"):
            if p.is_file() and p.parent.name not in ("claude", "registry"):
                haystacks.append(p.read_text(errors="replace"))
        for secret in self.secrets():
            for h in haystacks:
                assert secret not in h

    def make_fakes(self) -> None:
        for prog in ("claude", "docker", "uv"):
            exe = self.bin / prog
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKES}" {prog} "$@"\n')
            exe.chmod(0o755)


@pytest.fixture
def env(tmp_path, monkeypatch, deskapi_health):
    e = Env(tmp_path)
    for d in (e.bin, e.fake, e.home):
        d.mkdir()
    (e.deskapi / ".local").mkdir(parents=True)
    users = [
        {"email": f"{r}@example.test", "full_name": r.title(), "role": r, "token": tok,
         "token_id": i + 1}
        for i, (r, tok) in enumerate(e.seeds.items())
    ]  # fmt: skip
    (e.deskapi / ".local" / "tokens.json").write_text(json.dumps({"users": users}))
    e.make_fakes()
    for k in list(os.environ):
        if (
            k.startswith(("DESKAPI_", "MCP_", "FAKE_", "DEV_HTTP_", "CLAUDE_CONFIG"))
            or k == "FORCE"
        ):
            monkeypatch.delenv(k)
    monkeypatch.setenv("PATH", f"{e.bin}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_DIR", str(e.fake))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(e.home))
    monkeypatch.setenv("DESKAPI_DIR", str(e.deskapi))
    monkeypatch.setenv("DESKAPI_URL", deskapi_health)
    monkeypatch.setenv("DEV_HTTP_DIR", str(e.state))
    monkeypatch.setenv("MCP_PORT", str(e.port))
    monkeypatch.setenv("DEV_HTTP_HEALTH_TIMEOUT", "10")
    yield e
    # Never leave a fake server behind.
    for k in [k for k in os.environ if k.startswith("FAKE_") and k != "FAKE_DIR"]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("DESKAPI_DIR", str(e.deskapi))
    e.make_fakes()
    dev_http.main(["down"])
    for info in e.projects().values():
        if info.get("pid"):
            with contextlib.suppress(ProcessLookupError):
                os.kill(info["pid"], signal.SIGTERM)


def up(capsys, role="analyst", docker="1"):
    code = dev_http.main(["up", "--role", role, "--docker", docker])
    out, err = capsys.readouterr()
    return code, out, err


def down(capsys):
    code = dev_http.main(["down"])
    out, err = capsys.readouterr()
    return code, out, err


def assert_clean(env: Env, name="deskapi-http") -> None:
    assert env.active() == []
    assert name not in env.servers()
    assert not env.docker_running()
    assert not env.headers(name).exists()
    assert not dev_http.port_busy(env.port)


# --- happy paths -----------------------------------------------------------------------------


@pytest.mark.parametrize("docker", ["1", "0"])
def test_up_happy_path(env, capsys, docker):
    code, out, err = up(capsys, "analyst", docker)
    assert code == 0, err

    [active] = env.active()
    assert active["name"] == "dev-analyst" and active["dk"] == env.seeds["analyst"]
    add = next(c for c in env.calls("uv") if "add" in c["args"])
    assert add["args"][-4:] == ["--name", "dev-analyst", "--deskapi-token-file", "-"]
    assert add["args"][add["args"].index("--file") + 1] == str(env.registry)

    cfg = env.servers()["deskapi-http"]
    assert cfg["type"] == "http" and cfg["url"] == f"http://127.0.0.1:{env.port}/mcp"
    assert "Authorization" not in json.dumps(cfg)
    headers = env.headers()
    assert json.loads(headers.read_text()) == {"Authorization": f"Bearer {active['token']}"}
    assert stat.S_IMODE(headers.stat().st_mode) == 0o600
    assert stat.S_IMODE(headers.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(env.registry.parent.stat().st_mode) == 0o700

    for call in env.calls("claude"):
        assert call["cwd"] == str(env.deskapi)
        assert call["args"][-2:] == ["-s", "local"]
    assert [c["args"][1] for c in env.calls("claude")] == ["remove", "add-json"]

    state = env.state_json()
    assert state["name"] == "deskapi-http" and state["role"] == "analyst"
    assert state["token_id"] == active["id"] and state["port"] == env.port
    if docker == "1":
        assert [c["args"][:2] for c in env.calls("docker")] == [
            ["ps", "-q"], ["compose", "-f"], ["compose", "-f"],
        ]  # fmt: skip
        assert env.calls("docker")[0]["args"][-1] == "label=com.docker.compose.project=deskapi-mcp"
        [compose_up] = [c for c in env.calls("docker") if c["args"][5:6] == ["up"]]
        assert compose_up["args"][1:5] == ["-f", "docker-compose.dev.yml", "-p", DEV]
        assert compose_up["cwd"] == str(SCRIPT.parents[1])
        assert compose_up["env"]["MCP_TOKENS_DIR"] == str(env.registry.parent)
        assert compose_up["env"]["MCP_UID"] == str(os.getuid())
        assert compose_up["env"]["MCP_GID"] == str(os.getgid())
        assert compose_up["env"]["MCP_HOST_PORT"] == str(env.port)
        assert compose_up["env"]["MCP_NETWORK_ALIAS"] == "deskapi-mcp-dev"
        assert any(c["args"][5:6] == ["logs"] for c in env.calls("docker"))  # scanned once
        assert env.docker_running() and state["mode"] == "docker" and state["project"] == DEV
    else:
        assert env.calls("docker") == []
        server = next(c for c in env.calls("uv") if "--transport" in c["args"])
        assert server["env"]["MCP_TOKENS_FILE"] == str(env.registry)
        assert server["env"]["MCP_HOST"] == "127.0.0.1"
        pid = int((env.state / "run" / "server.pid").read_text())
        assert alive(pid)
        assert state["mode"] == "local" and state["pid"] == pid == state["pgid"]
        assert state["lstart"] == dev_http.lstart(pid)
        assert "Uvicorn running" in (env.state / "run" / "server.log").read_text()

    assert dev_http.port_busy(env.port)
    assert f"http://127.0.0.1:{env.port}/mcp" in out
    assert "deskapi-http" in out and "make dev-http-down" in out and "analyst" in out
    env.assert_no_secret_anywhere(out, err)


def test_helper_command_with_spaces_runs_in_a_shell(env, capsys):
    assert up(capsys)[0] == 0
    helper = env.servers()["deskapi-http"]["headersHelper"]
    assert " " in str(env.headers())
    assert shlex.split(helper) == ["cat", str(env.headers())]
    res = subprocess.run(["sh", "-c", helper], capture_output=True, text=True, check=True)
    headers = json.loads(res.stdout)
    assert list(headers) == ["Authorization"]
    assert headers["Authorization"] == f"Bearer {env.active()[0]['token']}"


def test_mcp_dev_name_is_used(env, capsys, monkeypatch):
    monkeypatch.setenv("MCP_DEV_NAME", "deskapi-http-selftest")
    assert up(capsys)[0] == 0
    assert "deskapi-http-selftest" in env.servers() and "deskapi-http" not in env.servers()
    assert down(capsys)[0] == 0
    assert_clean(env, "deskapi-http-selftest")


@pytest.mark.parametrize("docker", ["1", "0"])
def test_role_switch(env, capsys, docker):
    assert up(capsys, "analyst", docker)[0] == 0
    first_pid = env.state_json().get("pid")
    code, out, err = up(capsys, "manager", docker)
    assert code == 0, err

    assert [e["name"] for e in env.active()] == ["dev-manager"]
    assert [e["name"] for e in env.entries() if e["revoked"]] == ["dev-analyst"]
    assert all(e["dk"] == "" for e in env.entries() if e["revoked"])
    headers = json.loads(env.headers().read_text())
    assert headers["Authorization"] == f"Bearer {env.active()[0]['token']}"
    assert list(env.servers()) == ["deskapi-http"]
    assert "previous run" in out
    if docker == "1":
        actions = [c["args"][5] for c in env.calls("docker") if c["args"][0] == "compose"]
        assert actions == ["up", "logs", "down", "up", "logs"]
        assert {c["args"][4] for c in env.calls("docker") if c["args"][0] == "compose"} == {DEV}
    else:
        assert not alive(first_pid)
    env.assert_no_secret_anywhere(out, err)


def test_up_twice_same_role(env, capsys):
    assert up(capsys, "support")[0] == 0
    assert up(capsys, "support")[0] == 0
    assert [e["name"] for e in env.active()] == ["dev-support"]


def test_role_defaults_to_support(env, capsys):
    assert dev_http.main(["up"]) == 0
    assert [e["name"] for e in env.active()] == ["dev-support"]


def test_issue_reads_the_id_from_add_not_from_list(env, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_UV_LIST", "fail")
    code, _, err = up(capsys)
    assert code == 0, err
    assert env.state_json()["token_id"] == env.active()[0]["id"]


# --- down ------------------------------------------------------------------------------------


@pytest.mark.parametrize("docker", ["1", "0"])
def test_down_cleans_everything(env, capsys, docker):
    assert up(capsys, "support", docker)[0] == 0
    code, out, err = down(capsys)
    assert code == 0, err
    assert_clean(env)
    assert "removed deskapi-http from Claude Code" in out
    assert "revoked dev-support" in out
    assert "stopped" in out
    assert not (env.state / "run" / "server.pid").exists()
    assert not (env.state / "state.json").exists()
    env.assert_no_secret_anywhere(out, err)
    code, out, _ = down(capsys)  # twice is fine
    assert code == 0 and "nothing to clean up" in out


def test_down_when_nothing_ever_ran(env, capsys):
    code, out, _ = down(capsys)
    assert code == 0 and "nothing to clean up" in out
    assert env.calls("docker") == []  # no state: never stops a container it did not start
    assert env.calls("claude") == []  # no entry of ours: nothing removed


def test_down_without_deskapi_folder_still_revokes(env, capsys, monkeypatch):
    assert up(capsys)[0] == 0
    monkeypatch.setenv("DESKAPI_DIR", str(env.root / "missing"))
    code, _, err = down(capsys)
    assert code == 1 and "Claude Code not checked" in err
    assert env.active() == [] and not env.docker_running()
    assert env.state_json() == {"name": "deskapi-http"}


def test_down_with_claude_missing_still_stops_and_revokes(env, capsys):
    assert up(capsys, docker="0")[0] == 0
    pid = env.state_json()["pid"]
    (env.bin / "claude").unlink()
    code, out, err = down(capsys)
    assert code == 1 and "`claude` is not on PATH" in err
    assert env.active() == [] and not alive(pid) and not env.headers().exists()
    assert "revoked dev-analyst" in out
    assert env.state_json() == {"name": "deskapi-http"}  # retried by the next down
    env.make_fakes()
    code, out, _ = down(capsys)
    assert code == 0 and "removed deskapi-http" in out
    assert_clean(env)
    assert not (env.state / "state.json").exists()


def test_down_with_compose_down_failing_still_revokes(env, capsys, monkeypatch):
    assert up(capsys)[0] == 0
    monkeypatch.setenv("FAKE_DOCKER_DOWN", "fail")
    code, out, err = down(capsys)
    assert code == 1 and "compose -p deskapi-mcp-dev down` failed" in err
    assert env.active() == [] and "deskapi-http" not in env.servers()
    assert not env.headers().exists()
    assert env.state_json()["mode"] == "docker" and env.state_json()["project"] == DEV
    monkeypatch.delenv("FAKE_DOCKER_DOWN")
    code, out, _ = down(capsys)
    assert code == 0 and "stopped the deskapi-mcp-dev container" in out
    assert_clean(env)


def test_claude_remove_failing_keeps_the_name(env, capsys, monkeypatch):
    assert up(capsys)[0] == 0
    monkeypatch.setenv("FAKE_CLAUDE_REMOVE", "fail")
    code, _, err = down(capsys)
    assert code == 1 and "claude mcp remove deskapi-http` failed" in err
    assert env.active() == [] and not env.docker_running()
    assert env.state_json() == {"name": "deskapi-http"}


def test_down_never_stops_the_user_project(env, capsys):
    env.state.mkdir(parents=True)
    (env.state / "state.json").write_text(json.dumps({"mode": "docker", "project": "deskapi-mcp"}))
    code, _, err = down(capsys)
    assert code == 1 and "refusing to stop the deskapi-mcp project" in err
    assert env.calls("docker") == []


# --- entries dev-http did not create ---------------------------------------------------------

FOREIGN = [
    {"type": "http", "url": "http://127.0.0.1:8765/mcp", "headers": {"Authorization": "x"}},
    {"type": "http", "url": "http://127.0.0.1:8765/mcp", "headersHelper": "cat /elsewhere"},
]


@pytest.mark.parametrize("config", FOREIGN)
def test_foreign_entry_is_left_alone(env, capsys, monkeypatch, config):
    env.set_entry("deskapi-http", config)
    code, _, err = up(capsys)
    assert code == 1 and "did not create" in err and "FORCE=1" in err
    assert env.entries() == [] and [c for c in env.calls("docker") if c["args"][0] != "ps"] == []
    assert env.servers()["deskapi-http"] == config

    code, out, _ = down(capsys)
    assert code == 0 and env.servers()["deskapi-http"] == config
    assert env.calls("claude") == []

    monkeypatch.setenv("FORCE", "1")
    code, out, err = up(capsys)
    assert code == 0, err
    assert "FORCE=1: removed the existing deskapi-http" in out
    assert env.servers()["deskapi-http"]["headersHelper"].startswith("cat ")
    monkeypatch.delenv("FORCE")
    assert down(capsys)[0] == 0
    assert "deskapi-http" not in env.servers()


def test_foreign_entry_survives_down_after_our_run_with_another_name(env, capsys, monkeypatch):
    env.set_entry("deskapi-http", FOREIGN[0])
    monkeypatch.setenv("MCP_DEV_NAME", "deskapi-http-selftest")
    assert up(capsys)[0] == 0
    monkeypatch.delenv("MCP_DEV_NAME")
    code, out, _ = down(capsys)  # state names the selftest entry; the default is foreign
    assert code == 0
    assert "deskapi-http-selftest" not in env.servers()
    assert env.servers()["deskapi-http"] == FOREIGN[0]


def test_unreadable_claude_config_counts_as_foreign(env, capsys):
    env.claude_config.write_text("{not json")
    code, _, err = up(capsys)
    assert code == 1 and "did not create" in err


def test_user_project_running_is_refused(env, capsys):
    (env.fake / "docker.json").write_text(json.dumps({"deskapi-mcp": {"pid": None}}))
    code, _, err = up(capsys)
    assert code == 1 and "make docker-down" in err
    assert env.entries() == []
    assert [c["args"][0] for c in env.calls("docker")] == ["ps"]
    assert env.projects() == {"deskapi-mcp": {"pid": None}}


# --- process safety --------------------------------------------------------------------------


def _local_state(env, **rec):
    env.state.mkdir(parents=True, exist_ok=True)
    (env.state / "state.json").write_text(json.dumps({"mode": "local", **rec}))


def test_dead_pid_is_not_signalled(env, capsys):
    proc = subprocess.Popen(["/bin/sleep", "0"], start_new_session=True)
    proc.wait()
    _local_state(env, pid=proc.pid, pgid=proc.pid, lstart="x", port=env.port)
    code, out, _ = down(capsys)
    assert code == 0 and "not signalled" in out


def test_reused_pid_is_not_signalled(env, capsys):
    other = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        start = dev_http.lstart(other.pid)
        _local_state(env, pid=other.pid, pgid=other.pid, lstart=start, port=env.port)
        code, out, _ = down(capsys)
        assert code == 0 and "not signalled" in out
        assert other.poll() is None  # not our command: alive
    finally:
        other.kill()
        other.wait()


def test_our_server_with_another_start_time_is_not_signalled(env, capsys):
    assert up(capsys, docker="0")[0] == 0
    state = env.state_json()
    (env.state / "state.json").write_text(
        json.dumps({**state, "lstart": "Mon Jan  1 00:00:00 2001"})
    )
    code, out, _ = down(capsys)
    assert "not signalled" in out and alive(state["pid"])
    os.killpg(state["pgid"], signal.SIGTERM)
    for _ in range(50):
        if not alive(state["pid"]):
            break
        time.sleep(0.1)


def test_orphaned_group_members_are_stopped(env, capsys):
    # The group leader (sh) exits; the server it started stays in the group.
    server = (
        f'"{sys.executable}" "{FAKES}" uv run --directory "{SCRIPT.parents[1]}" deskapi-mcp '
        f"--transport http --port {env.port}"
    )
    leader = subprocess.Popen(
        ["/bin/sh", "-c", f"{server} >/dev/null 2>&1 & exit 0"], start_new_session=True
    )
    leader.wait()
    for _ in range(50):
        if dev_http.port_busy(env.port):
            break
        time.sleep(0.1)
    members = dev_http.group_members(leader.pid)
    assert members
    _local_state(env, pid=leader.pid, pgid=leader.pid, lstart="gone", port=env.port)
    code, out, _ = down(capsys)
    assert code == 0 and "stopped the local server" in out
    assert not any(alive(p) for p, _ in members)


def test_foreign_listener_answering_healthz_is_detected(env, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SERVER", "sleep")  # our server never binds
    monkeypatch.setattr(dev_http, "port_busy", lambda port: False)
    intruder = http_server(env.port, "/healthz")
    try:
        code, out, err = up(capsys, docker="0")
    finally:
        intruder.shutdown()
        intruder.server_close()
    assert code == 1 and "not from the server this run started" in err and "Rolled back." in err
    assert env.active() == [] and "deskapi-http" not in env.servers()
    assert not (env.state / "state.json").exists()
    ps = subprocess.run(["/bin/ps", "-A", "-o", "command="], capture_output=True, text=True)
    assert not [
        ln for ln in ps.stdout.splitlines() if f"--port {env.port}" in ln and "uv run" in ln
    ]


# --- signals ---------------------------------------------------------------------------------


@pytest.mark.parametrize("docker", ["1", "0"])
def test_sigterm_during_up_rolls_back(env, capsys, monkeypatch, docker):
    def interrupted(cfg, rec=None):
        assert env.state_json()["mode"] == ("docker" if docker == "1" else "local")  # early
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)
        raise AssertionError("not interrupted")

    monkeypatch.setattr(dev_http, "wait_healthy", interrupted)
    code, out, err = up(capsys, "support", docker)
    assert code == 128 + signal.SIGTERM and "stopped by signal" in err
    assert_clean(env)
    assert not (env.state / "state.json").exists()
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    env.assert_no_secret_anywhere(out, err)


# --- failures --------------------------------------------------------------------------------


def test_unknown_role(env, capsys):
    code, _, err = up(capsys, "admin")
    assert code == 1 and "unknown ROLE 'admin'" in err and "support, analyst, manager" in err
    assert env.calls() == []


def test_tokens_file_missing(env, capsys):
    (env.deskapi / ".local" / "tokens.json").unlink()
    code, _, err = up(capsys)
    assert code == 1 and "tokens file not found" in err
    assert "make reseed" in err and "make create-token" in err
    assert env.calls() == []


def test_deskapi_folder_missing_is_the_first_error(env, capsys, monkeypatch):
    monkeypatch.setenv("DESKAPI_DIR", str(env.root / "nope"))
    code, _, err = up(capsys)
    assert code == 1 and "DeskAPI folder not found" in err and "tokens file" not in err


def test_role_missing_from_tokens_file(env, capsys):
    path = env.deskapi / ".local" / "tokens.json"
    data = json.loads(path.read_text())
    data["users"] = [u for u in data["users"] if u["role"] != "manager"]
    path.write_text(json.dumps(data))
    code, _, err = up(capsys, "manager")
    assert code == 1 and "no manager user" in err


def test_tokens_file_override(env, capsys, monkeypatch):
    other = env.root / "other.json"
    other.write_text(json.dumps({"users": [{"role": "analyst", "token": "dk_" + "z" * 43}]}))
    monkeypatch.setenv("DESKAPI_TOKENS_FILE", str(other))
    assert up(capsys)[0] == 0
    assert env.active()[0]["dk"] == "dk_" + "z" * 43


@pytest.mark.parametrize("missing", ["claude", "docker", "uv"])
def test_tool_not_on_path(env, capsys, missing):
    (env.bin / missing).unlink()
    code, _, err = up(capsys, docker="1")
    assert code == 1 and f"not on PATH: {missing}" in err
    assert env.entries() == []


def test_docker_not_needed_for_local(env, capsys):
    (env.bin / "docker").unlink()
    assert up(capsys, docker="0")[0] == 0


def test_deskapi_unreachable(env, capsys, monkeypatch):
    monkeypatch.setenv("DESKAPI_URL", f"http://127.0.0.1:{free_port()}")
    code, _, err = up(capsys)
    assert code == 1 and "DeskAPI is not reachable" in err and "make up" in err
    assert env.calls() == []


def test_port_busy(env, capsys):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", env.port))
        s.listen()
        code, _, err = up(capsys)
    assert code == 1 and f"port {env.port} is in use" in err
    assert env.entries() == []


def test_preflight_failure_keeps_the_running_setup(env, capsys):
    assert up(capsys, "analyst")[0] == 0
    assert up(capsys, "nope")[0] == 1
    assert [e["name"] for e in env.active()] == ["dev-analyst"]
    assert "deskapi-http" in env.servers() and env.docker_running()


def test_failed_teardown_aborts_up(env, capsys, monkeypatch):
    assert up(capsys, "analyst")[0] == 0
    monkeypatch.setenv("FAKE_DOCKER_DOWN", "fail")
    code, _, err = up(capsys, "manager")
    assert code == 1 and "could not undo the previous run" in err
    assert env.active() == []  # the old token is revoked anyway
    assert not any(e["name"] == "dev-manager" for e in env.entries())


def _never_healthy(cfg, rec=None):
    raise dev_http.DevHttpError(
        f"http://127.0.0.1:{cfg.port}/healthz did not answer ok within 1 s."
    )


FAILURES = [
    # (docker, env var, value, message)
    ("1", "FAKE_DOCKER_UP", "fail", "`docker compose up` failed"),
    ("1", "FAKE_DOCKER_LOGS", "leak", "token-shaped value is in the container log"),
    ("1", "FAKE_DOCKER_LOGS", "fail", "could not read the container log"),
    ("1", "FAKE_CLAUDE_ADD", "fail", "`claude mcp add-json deskapi-http` failed"),
    ("0", "FAKE_CLAUDE_ADD", "fail", "`claude mcp add-json deskapi-http` failed"),
    ("0", "FAKE_SERVER", "unhealthy", "did not answer ok within 1 s"),
    ("1", "FAKE_SERVER", "unhealthy", "did not answer ok within 1 s"),  # patched, see below
    ("0", "FAKE_SERVER", "crash", "the server exited during startup"),
    ("0", "FAKE_SERVER", "leak", "token-shaped value"),
    ("1", "FAKE_UV_ADD", "fail", "`tokens add` failed: deskapi-mcp: DeskAPI refused"),
    ("1", "FAKE_UV_ADD", "garbage", "printed no mcp_ token"),
    ("1", "FAKE_UV_ADD", "noid", "printed no `Added token tok_...` line"),
]


@pytest.mark.parametrize(("docker", "var", "value", "message"), FAILURES)
def test_failure_rolls_back(env, capsys, monkeypatch, docker, var, value, message):
    monkeypatch.setenv(var, value)
    monkeypatch.setenv("DEV_HTTP_HEALTH_TIMEOUT", "1")
    if docker == "1" and var == "FAKE_SERVER":
        # The fake container always serves /healthz: make the wait fail instead.
        monkeypatch.setattr(dev_http, "wait_healthy", _never_healthy)
    code, out, err = up(capsys, "support", docker)
    assert code == 1
    assert message in err and "Rolled back." in err
    assert_clean(env)
    assert not (env.state / "state.json").exists()
    env.assert_no_secret_anywhere(out, err)


def test_real_healthz_timeout(env, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SERVER", "unhealthy")
    monkeypatch.setenv("DEV_HTTP_HEALTH_TIMEOUT", "0.5")
    code, _, err = up(capsys, docker="0")
    assert code == 1 and f"127.0.0.1:{env.port}/healthz did not answer ok" in err


def test_log_check_tells_to_rotate_a_seed_token(env):
    cfg = dev_http.load_config()
    dk = "dk_" + "q" * 43
    with pytest.raises(dev_http.DevHttpError) as exc:
        dev_http.check_text(cfg, f"x {dk} y", [dk], "server.log")
    assert "rotate it" in str(exc.value) and "make create-token" in str(exc.value)
    assert dk not in str(exc.value)
    with pytest.raises(dev_http.DevHttpError) as exc:
        dev_http.check_text(cfg, "mcp_" + "m" * 43, [], "server.log")
    assert "rotate" not in str(exc.value)
    dev_http.check_text(cfg, "INFO all fine", [dk], "server.log")


# --- parsing ---------------------------------------------------------------------------------


def test_parse_list_reads_the_real_cli_output(tmp_path, monkeypatch, capsys):
    import deskapi_mcp.cli as cli
    from deskapi_mcp.auth import add_token, revoke_token

    path = tmp_path / "reg" / "mcp_tokens.json"
    a, _ = add_token(path, "dev-analyst", "dk_" + "a" * 43)
    b, _ = add_token(path, "dev-support", "dk_" + "s" * 43)
    revoke_token(path, token_id=a.id)
    for k in list(os.environ):
        if k.startswith(("DESKAPI_", "MCP_")):
            monkeypatch.delenv(k)
    cli.main(["tokens", "--file", str(path), "list"])
    rows = dev_http.parse_list(capsys.readouterr().out)
    assert rows == [(a.id, "dev-analyst", False), (b.id, "dev-support", True)]


def test_added_line_matches_the_real_cli(tmp_path, monkeypatch, capsys):
    import io

    import deskapi_mcp.cli as cli

    for k in list(os.environ):
        if k.startswith(("DESKAPI_", "MCP_")):
            monkeypatch.delenv(k)
    monkeypatch.setattr("sys.stdin", io.StringIO("dk_" + "b" * 43 + "\n"))
    path = tmp_path / "reg" / "mcp_tokens.json"
    cli.main(["tokens", "--file", str(path), "add", "--name", "dev-support",
              "--deskapi-token-file", "-", "--no-verify"])  # fmt: skip
    out, err = capsys.readouterr()
    [m] = dev_http.ADDED_RE.finditer(err)
    assert m.group(1).startswith("tok_") and m.group(2) == "dev-support"
    assert dev_http.MCP_RE.fullmatch(out.strip())


def test_token_regexes_match_the_package():
    from deskapi_mcp.auth import MCP_TOKEN_RE
    from deskapi_mcp.config import TOKEN_RE

    assert dev_http.MCP_RE.pattern == MCP_TOKEN_RE.pattern
    assert dev_http.DK_RE.pattern == TOKEN_RE.pattern


def test_bad_settings(env, capsys, monkeypatch):
    monkeypatch.setenv("MCP_DEV_NAME", "bad name; rm")
    code, _, err = up(capsys)
    assert code == 1 and "MCP_DEV_NAME" in err
    monkeypatch.setenv("MCP_DEV_NAME", "deskapi-ok")
    monkeypatch.setenv("MCP_PORT", "99999")
    code, _, err = up(capsys)
    assert code == 1 and "MCP_PORT" in err


def test_dev_compose_file_renames_the_service():
    # Docker adds the service name as a DNS alias: the dev container must not be deskapi-mcp.
    text = (SCRIPT.parents[1] / "docker-compose.dev.yml").read_text()
    assert "name: deskapi-mcp-dev" in text
    assert "\n  deskapi-mcp-dev:\n    extends:" in text
    assert "service: deskapi-mcp\n" in text
    base = (SCRIPT.parents[1] / "docker-compose.yml").read_text()
    assert 'aliases: ["${MCP_NETWORK_ALIAS:-deskapi-mcp}"]' in base
    assert "MCP_ALLOWED_HOSTS: ${MCP_NETWORK_ALIAS:-deskapi-mcp}:8765" in base
    assert dev_http.DEV_SERVICE == dev_http.DEV_ALIAS == dev_http.DEV_PROJECT


# --- re-review minors ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["[]", '"x"', '{"projects": []}', '{"projects": {"%s": []}}',
     '{"projects": {"%s": {"mcpServers": []}}}', "null"],
)  # fmt: skip
def test_odd_claude_config_counts_as_foreign_and_down_still_cleans(env, capsys, text):
    assert up(capsys)[0] == 0
    pid = env.projects()[DEV]["pid"]
    env.claude_config.write_text(text.replace("%s", str(env.deskapi)))
    assert dev_http.claude_entry(dev_http.load_config(), "deskapi-http") in ("foreign", "absent")
    code, out, err = down(capsys)
    assert env.active() == [] and not env.docker_running() and not alive(pid)
    assert code in (0, 1)


def test_teardown_survives_claude_entry_crashing(env, capsys, monkeypatch):
    assert up(capsys)[0] == 0

    def boom(cfg, name):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(dev_http, "claude_entry", boom)
    code, _, err = down(capsys)
    assert code == 1 and "could not check" in err
    assert env.active() == [] and not env.docker_running()
    assert env.state_json() == {"name": "deskapi-http"}


def test_signal_between_popen_and_undo_registration_still_rolls_back(env, capsys, monkeypatch):
    real_lstart = dev_http.lstart
    fired = []

    def lstart_with_signal(pid):
        if not fired:
            fired.append(pid)
            # Thread-directed, like a signal to the single-threaded CLI: a process-directed
            # one could be taken by this test process's helper threads, which do not block it.
            signal.pthread_kill(threading.get_ident(), signal.SIGTERM)  # inside local_up
        return real_lstart(pid)

    monkeypatch.setattr(dev_http, "lstart", lstart_with_signal)
    code, out, err = up(capsys, docker="0")
    assert code == 128 + signal.SIGTERM
    assert fired and not alive(fired[0])
    assert_clean(env)
    assert not (env.state / "state.json").exists()


def test_second_signal_during_rollback_does_not_abort_it(env, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_ADD", "fail")
    real_down = dev_http.docker_down

    def down_with_signal(cfg, project=DEV):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.2)
        return real_down(cfg, project)

    monkeypatch.setattr(dev_http, "docker_down", down_with_signal)
    code, out, err = up(capsys)
    assert code == 1 and "Rolled back." in err
    assert_clean(env)  # the revoke after docker_down still ran
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_dev_compose_uses_its_own_image_tag():
    text = (SCRIPT.parents[1] / "docker-compose.dev.yml").read_text()
    assert "\n    image: deskapi-mcp-dev:local\n" in text


@pytest.mark.parametrize("name", ["mydev", "deskapi", "deskapihttp", "x-deskapi-http"])
def test_dev_name_must_start_with_deskapi(env, capsys, monkeypatch, name):
    monkeypatch.setenv("MCP_DEV_NAME", name)
    code, _, err = up(capsys)
    assert code == 1 and "must start with deskapi- or deskapi_" in err
    assert env.calls() == []


def test_underscore_dev_name_is_accepted(env, capsys, monkeypatch):
    monkeypatch.setenv("MCP_DEV_NAME", "deskapi_http_selftest")
    assert up(capsys)[0] == 0
    assert "deskapi_http_selftest" in env.servers()


def test_name_is_in_state_before_claude_add(env, capsys, monkeypatch):
    seen = []
    real_add = dev_http.claude_add

    def add(cfg, headers):
        seen.append(env.state_json().get("name"))
        return real_add(cfg, headers)

    monkeypatch.setattr(dev_http, "claude_add", add)
    assert up(capsys)[0] == 0
    assert seen == ["deskapi-http"]
