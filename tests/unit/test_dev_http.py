"""`scripts/dev_http.py` (`make dev-http` / `make dev-http-down`) against fake `claude`,
`docker` and `uv` executables (`devhttp_fakes.py`) and a fake DeskAPI `/health`.

All tokens are fake and built at runtime.
"""

import http.server
import importlib.util
import json
import os
import signal
import socket
import stat
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parents[1] / "scripts" / "dev_http.py"
FAKES = HERE / "devhttp_fakes.py"
ROLES = ("support", "analyst", "manager")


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


class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture
def deskapi_health():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


class Env:
    def __init__(self, root: Path):
        self.root = root
        self.bin = root / "bin"
        self.fake = root / "fake"
        self.deskapi = (root / "deskapi").resolve()
        self.state = root / "state"
        self.seeds = {r: "dk_" + r[0] * 43 for r in ROLES}  # fake, right format
        self.port = free_port()

    @property
    def registry(self) -> Path:
        return self.state / "registry" / "mcp_tokens.json"

    def entries(self) -> list[dict]:
        return json.loads(self.registry.read_text()) if self.registry.exists() else []

    def active(self) -> list[dict]:
        return [e for e in self.entries() if not e["revoked"]]

    def calls(self, prog: str | None = None) -> list[dict]:
        path = self.fake / "calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        calls = [json.loads(ln) for ln in lines]
        return [c for c in calls if prog is None or c["prog"] == prog]

    def claude_db(self) -> dict:
        path = self.fake / "claude.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def secrets(self) -> list[str]:
        return [*self.seeds.values(), *(e["token"] for e in self.entries())]

    def docker_running(self) -> bool:
        pid_file = self.fake / "docker.pid"
        if not pid_file.exists():
            return False
        try:
            os.kill(int(pid_file.read_text()), 0)
            return True
        except ProcessLookupError:
            return False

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


@pytest.fixture
def env(tmp_path, monkeypatch, deskapi_health):
    e = Env(tmp_path)
    e.bin.mkdir()
    e.fake.mkdir()
    (e.deskapi / ".local").mkdir(parents=True)
    users = [
        {
            "email": f"{r}@example.test",
            "full_name": r.title(),
            "role": r,
            "token": tok,
            "token_id": i + 1,
        }
        for i, (r, tok) in enumerate(e.seeds.items())
    ]
    (e.deskapi / ".local" / "tokens.json").write_text(json.dumps({"users": users}))
    for prog in ("claude", "docker", "uv"):
        exe = e.bin / prog
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKES}" {prog} "$@"\n')
        exe.chmod(0o755)
    for k in list(os.environ):
        if k.startswith(("DESKAPI_", "MCP_", "FAKE_", "DEV_HTTP_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("PATH", f"{e.bin}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_DIR", str(e.fake))
    monkeypatch.setenv("DESKAPI_DIR", str(e.deskapi))
    monkeypatch.setenv("DESKAPI_URL", deskapi_health)
    monkeypatch.setenv("DEV_HTTP_DIR", str(e.state))
    monkeypatch.setenv("MCP_PORT", str(e.port))
    monkeypatch.setenv("DEV_HTTP_HEALTH_TIMEOUT", "10")
    yield e
    # Never leave a fake server behind.
    for k in [k for k in os.environ if k.startswith("FAKE_") and k != "FAKE_DIR"]:
        monkeypatch.delenv(k)
    dev_http.main(["down"])
    pid_file = e.fake / "docker.pid"
    if pid_file.exists():
        with __import__("contextlib").suppress(ProcessLookupError):
            os.kill(int(pid_file.read_text()), signal.SIGTERM)


def up(capsys, role="analyst", docker="1"):
    code = dev_http.main(["up", "--role", role, "--docker", docker])
    out, err = capsys.readouterr()
    return code, out, err


def entry(env: Env, name="deskapi-http") -> dict | None:
    return env.claude_db().get(str(env.deskapi), {}).get(name)


def assert_clean(env: Env, name="deskapi-http") -> None:
    assert env.active() == []
    assert entry(env, name) is None
    assert not env.docker_running()
    assert not (env.state / "claude" / f"{name}.json").exists()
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

    cfg = entry(env)
    assert cfg["type"] == "http" and cfg["url"] == f"http://127.0.0.1:{env.port}/mcp"
    assert "Authorization" not in json.dumps(cfg)
    headers = env.state / "claude" / "deskapi-http.json"
    assert cfg["headersHelper"] == f"cat {headers}"
    assert json.loads(headers.read_text()) == {"Authorization": f"Bearer {active['token']}"}
    assert stat.S_IMODE(headers.stat().st_mode) == 0o600
    assert stat.S_IMODE(headers.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(env.registry.parent.stat().st_mode) == 0o700

    for call in env.calls("claude"):
        assert call["cwd"] == str(env.deskapi)
        assert call["args"][-2:] == ["-s", "local"]
    assert [c["args"][1] for c in env.calls("claude")] == ["remove", "remove", "add-json"]

    if docker == "1":
        [compose_up] = [c for c in env.calls("docker") if c["args"][1] == "up"]
        assert compose_up["cwd"] == str(SCRIPT.parents[1])
        assert compose_up["env"]["MCP_TOKENS_DIR"] == str(env.registry.parent)
        assert compose_up["env"]["MCP_UID"] == str(os.getuid())
        assert compose_up["env"]["MCP_GID"] == str(os.getgid())
        assert compose_up["env"]["MCP_HOST_PORT"] == str(env.port)
        assert env.docker_running()
    else:
        assert env.calls("docker") == []
        server = next(c for c in env.calls("uv") if "--transport" in c["args"])
        assert server["env"]["MCP_TOKENS_FILE"] == str(env.registry)
        assert server["env"]["MCP_HOST"] == "127.0.0.1"
        pid = int((env.state / "run" / "server.pid").read_text())
        os.kill(pid, 0)
        assert "Uvicorn running" in (env.state / "run" / "server.log").read_text()

    assert dev_http.port_busy(env.port)
    assert f"http://127.0.0.1:{env.port}/mcp" in out
    assert "deskapi-http" in out and "make dev-http-down" in out and "analyst" in out
    env.assert_no_secret_anywhere(out, err)


def test_mcp_dev_name_is_used(env, capsys, monkeypatch):
    monkeypatch.setenv("MCP_DEV_NAME", "deskapi-http-selftest")
    assert up(capsys)[0] == 0
    assert entry(env, "deskapi-http-selftest") is not None
    assert entry(env) is None
    assert dev_http.main(["down"]) == 0
    assert_clean(env, "deskapi-http-selftest")


@pytest.mark.parametrize("docker", ["1", "0"])
def test_role_switch(env, capsys, docker):
    assert up(capsys, "analyst", docker)[0] == 0
    first_pid = (env.state / "run" / "server.pid").read_text() if docker == "0" else None
    code, out, err = up(capsys, "manager", docker)
    assert code == 0, err

    assert [e["name"] for e in env.active()] == ["dev-manager"]
    assert [e["name"] for e in env.entries() if e["revoked"]] == ["dev-analyst"]
    assert all(e["dk"] == "" for e in env.entries() if e["revoked"])
    headers = json.loads((env.state / "claude" / "deskapi-http.json").read_text())
    assert headers["Authorization"] == f"Bearer {env.active()[0]['token']}"
    assert list(env.claude_db()[str(env.deskapi)]) == ["deskapi-http"]
    assert "previous run" in out
    if docker == "1":
        assert [c["args"][1] for c in env.calls("docker")] == ["up", "down", "up"]
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(int(first_pid), 0)
    env.assert_no_secret_anywhere(out, err)


def test_up_twice_same_role(env, capsys):
    assert up(capsys, "support")[0] == 0
    assert up(capsys, "support")[0] == 0
    assert [e["name"] for e in env.active()] == ["dev-support"]


def test_role_defaults_to_support(env, capsys):
    assert dev_http.main(["up"]) == 0
    assert [e["name"] for e in env.active()] == ["dev-support"]


# --- down ------------------------------------------------------------------------------------


@pytest.mark.parametrize("docker", ["1", "0"])
def test_down_cleans_everything(env, capsys, docker):
    assert up(capsys, "support", docker)[0] == 0
    assert dev_http.main(["down"]) == 0
    out, err = capsys.readouterr()
    assert_clean(env)
    assert "removed deskapi-http from Claude Code" in out
    assert "revoked dev-support" in out
    assert "stopped" in out
    assert not (env.state / "run" / "server.pid").exists()
    env.assert_no_secret_anywhere(out, err)
    assert dev_http.main(["down"]) == 0  # twice is fine
    assert "nothing to clean up" in capsys.readouterr().out


def test_down_when_nothing_ever_ran(env, capsys):
    assert dev_http.main(["down"]) == 0
    out, _ = capsys.readouterr()
    assert "nothing to clean up" in out
    assert env.calls("docker") == []  # no state: never stops a container it did not start
    assert [c["args"][:2] for c in env.calls("claude")] == [["mcp", "remove"]]


def test_down_without_deskapi_folder(env, capsys, monkeypatch):
    monkeypatch.setenv("DESKAPI_DIR", str(env.root / "missing"))
    assert dev_http.main(["down"]) == 0
    assert "Claude Code left alone" in capsys.readouterr().out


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
    assert entry(env) is not None and env.docker_running()


FAILURES = [
    # (docker, env var, value, message)
    ("1", "FAKE_DOCKER_UP", "fail", "`docker compose up` failed"),
    ("1", "FAKE_CLAUDE_ADD", "fail", "`claude mcp add-json deskapi-http` failed"),
    ("0", "FAKE_CLAUDE_ADD", "fail", "`claude mcp add-json deskapi-http` failed"),
    ("0", "FAKE_SERVER", "unhealthy", "did not answer ok within 1 s"),
    ("1", "FAKE_SERVER", "unhealthy", "did not answer ok within 1 s"),  # docker: see below
    ("0", "FAKE_SERVER", "crash", "the server exited during startup"),
    ("0", "FAKE_SERVER", "leak", "token-shaped value"),
    ("1", "FAKE_UV_ADD", "fail", "`tokens add` failed: deskapi-mcp: DeskAPI refused"),
    ("1", "FAKE_UV_ADD", "garbage", "printed no mcp_ token"),
]


@pytest.mark.parametrize(("docker", "var", "value", "message"), FAILURES)
def test_failure_rolls_back(env, capsys, monkeypatch, docker, var, value, message):
    monkeypatch.setenv(var, value)
    monkeypatch.setenv("DEV_HTTP_HEALTH_TIMEOUT", "1")
    if docker == "1" and var == "FAKE_SERVER":
        # The fake container always serves /healthz: point the wait at a dead port instead.
        monkeypatch.setattr(dev_http, "wait_healthy", _never_healthy)
    code, out, err = up(capsys, "support", docker)
    assert code == 1
    assert message in err and "Rolled back." in err
    assert_clean(env)
    assert not (env.state / "state.json").exists()
    env.assert_no_secret_anywhere(out, err)


def _never_healthy(cfg, pid=None):
    raise dev_http.DevHttpError(
        f"http://127.0.0.1:{cfg.port}/healthz did not answer ok within 1 s."
    )


def test_real_healthz_timeout(env, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SERVER", "unhealthy")
    monkeypatch.setenv("DEV_HTTP_HEALTH_TIMEOUT", "0.5")
    code, _, err = up(capsys, docker="0")
    assert code == 1 and f"127.0.0.1:{env.port}/healthz did not answer ok" in err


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


def test_token_regexes_match_the_package():
    from deskapi_mcp.auth import MCP_TOKEN_RE
    from deskapi_mcp.config import TOKEN_RE

    assert dev_http.MCP_RE.pattern == MCP_TOKEN_RE.pattern
    assert dev_http.DK_RE.pattern == TOKEN_RE.pattern


def test_bad_settings(env, capsys, monkeypatch):
    monkeypatch.setenv("MCP_DEV_NAME", "bad name; rm")
    code, _, err = up(capsys)
    assert code == 1 and "MCP_DEV_NAME" in err
    monkeypatch.setenv("MCP_DEV_NAME", "ok")
    monkeypatch.setenv("MCP_PORT", "99999")
    code, _, err = up(capsys)
    assert code == 1 and "MCP_PORT" in err
