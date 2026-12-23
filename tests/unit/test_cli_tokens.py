"""`deskapi-mcp tokens ...` and the HTTP startup checks (C6)."""

import io
import json
import os
import stat

import pytest

import deskapi_mcp.cli as cli
from deskapi_mcp.auth import MCP_TOKEN_RE, hash_token, read_registry

from .conftest import BASE_URL

DK = "dk_" + "Q" * 43


@pytest.fixture
def reg(tmp_path, monkeypatch):
    path = tmp_path / "state" / "mcp_tokens.json"
    for k in list(os.environ):
        if k.startswith(("DESKAPI_", "MCP_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("MCP_TOKENS_FILE", str(path))
    monkeypatch.setenv("DESKAPI_URL", BASE_URL)
    return path


@pytest.fixture
def dk_file(tmp_path):
    p = tmp_path / "dk.txt"
    p.write_text(DK + "\n")
    return p


def add(dk_file, name="alice", *extra, verify=False):
    """`tokens add`; verification (the default) is skipped unless `verify`."""
    flags = [] if verify else ["--no-verify"]
    argv = ["tokens", "add", "--name", name, "--deskapi-token-file", str(dk_file)]
    cli.main([*argv, *flags, *extra])


def test_add_prints_token_once_and_stores_only_its_hash(reg, dk_file, capsys):
    add(dk_file)
    out, err = capsys.readouterr()
    token = out.strip()
    assert out == token + "\n" and MCP_TOKEN_RE.fullmatch(token)
    assert token not in err and DK not in err and DK not in out
    text = reg.read_text()
    assert token not in text and hash_token(token) in text
    assert stat.S_IMODE(reg.stat().st_mode) == 0o600
    assert [e.name for e in read_registry(reg)] == ["alice"]


def test_add_from_stdin(reg, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(DK))
    cli.main(["tokens", "add", "--name", "bob", "--deskapi-token-file", "-", "--no-verify"])
    assert MCP_TOKEN_RE.fullmatch(capsys.readouterr().out.strip())
    assert read_registry(reg)[0].deskapi_token.get_secret_value() == DK


@pytest.mark.parametrize("content", ["", "dk_short", "mcp_" + "x" * 43, "${DESKAPI_TOKEN}"])
def test_add_rejects_bad_deskapi_token(reg, tmp_path, capsys, content):
    p = tmp_path / "bad.txt"
    p.write_text(content)
    with pytest.raises(SystemExit) as exc:
        add(p)
    out, err = capsys.readouterr()
    assert exc.value.code == 2 and out == "" and "wrong format" in err
    assert not content or content not in err
    assert not reg.exists()


def test_add_missing_token_file(reg, tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        add(tmp_path / "nope.txt")
    assert exc.value.code == 2 and "cannot read" in capsys.readouterr().err


def test_add_verify_checks_me_with_that_token(reg, dk_file, respx_mock, capsys):
    me = respx_mock.get(f"{BASE_URL}/api/v1/me").respond(
        200, json={"id": 5, "role": "support", "email": "a@x.test", "full_name": "A"}
    )
    add(dk_file, "alice", verify=True)
    out, err = capsys.readouterr()
    assert me.calls.last.request.headers["authorization"] == f"Bearer {DK}"
    assert "role support" in err and MCP_TOKEN_RE.fullmatch(out.strip())


def test_add_verify_failure_writes_nothing(reg, dk_file, respx_mock, capsys):
    respx_mock.get(f"{BASE_URL}/api/v1/me").respond(
        401, json={"error": {"code": "unauthorized", "message": "m"}}
    )
    with pytest.raises(SystemExit) as exc:
        add(dk_file, "alice", verify=True)
    out, err = capsys.readouterr()
    assert exc.value.code == 1 and out == "" and "refused the token" in err and DK not in err
    assert not reg.exists()


def test_list_and_revoke_never_show_tokens(reg, dk_file, capsys):
    add(dk_file, "alice")
    token = capsys.readouterr().out.strip()
    cli.main(["tokens", "list"])
    listing = capsys.readouterr().out
    assert "alice" in listing and "active" in listing
    assert token not in listing and DK not in listing and hash_token(token) not in listing
    cli.main(["tokens", "revoke", "--name", "alice"])
    assert "Revoked" in capsys.readouterr().out
    cli.main(["tokens", "list"])
    assert "revoked 20" in capsys.readouterr().out


def test_revoke_unknown_is_error(reg, dk_file, capsys):
    add(dk_file)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["tokens", "revoke", "--id", "tok_000000000000"])
    assert exc.value.code == 2 and "No active token" in capsys.readouterr().err


def test_tokens_file_option_overrides_env(reg, dk_file, tmp_path, capsys):
    other = tmp_path / "other.json"
    cli.main(
        [
            "tokens",
            "--file",
            str(other),
            "add",
            "--name",
            "x",
            "--deskapi-token-file",
            str(dk_file),
            "--no-verify",
        ]
    )
    assert other.exists() and not reg.exists()


# --- HTTP startup ----------------------------------------------------------------------------


@pytest.fixture
def fake_uvicorn(monkeypatch):
    seen = {}

    def run(app, **kw):
        seen["app"], seen["kw"] = app, kw

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", run)
    return seen


def test_http_refuses_to_start_without_registry(reg, fake_uvicorn, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--transport", "http"])
    assert exc.value.code == 2 and "does not exist" in capsys.readouterr().err
    assert not fake_uvicorn


def test_http_refuses_permissive_registry(reg, dk_file, fake_uvicorn, capsys):
    add(dk_file)
    capsys.readouterr()
    os.chmod(reg, 0o644)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--transport", "http"])
    assert exc.value.code == 2 and "chmod 600" in capsys.readouterr().err
    assert not fake_uvicorn


def test_http_starts_with_defaults_without_deskapi_token(reg, dk_file, fake_uvicorn, monkeypatch):
    add(dk_file)
    monkeypatch.setenv("DESKAPI_TOKEN", "dk_" + "Z" * 43)  # ignored over HTTP
    cli.main(["--transport", "http"])
    kw = fake_uvicorn["kw"]
    assert (kw["host"], kw["port"]) == ("127.0.0.1", 8765)
    assert kw["proxy_headers"] is False


def test_http_host_port_from_flags_and_env(reg, dk_file, fake_uvicorn, monkeypatch, caplog):
    add(dk_file)
    monkeypatch.setenv("MCP_PORT", "9001")
    cli.main(["--transport", "http", "--host", "0.0.0.0"])
    assert (fake_uvicorn["kw"]["host"], fake_uvicorn["kw"]["port"]) == ("0.0.0.0", 9001)
    assert "not loopback" in caplog.text


def test_host_flag_rejected_for_stdio(reg, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--host", "0.0.0.0"])
    assert exc.value.code == 2


def test_registry_json_shape(reg, dk_file, capsys):
    add(dk_file)
    data = json.loads(reg.read_text())
    assert data["tokens"][0]["revoked_at"] is None
    assert data["tokens"][0]["id"].startswith("tok_")


def test_add_verifies_by_default(reg, dk_file, respx_mock, capsys):
    me = respx_mock.get(f"{BASE_URL}/api/v1/me").respond(
        200, json={"id": 5, "role": "analyst", "email": "a@x.test", "full_name": "A"}
    )
    cli.main(["tokens", "add", "--name", "alice", "--deskapi-token-file", str(dk_file)])
    out, err = capsys.readouterr()
    assert me.call_count == 1 and "role analyst" in err and MCP_TOKEN_RE.fullmatch(out.strip())


def test_add_no_verify_makes_no_request(reg, dk_file, respx_mock, capsys):
    anything = respx_mock.route().respond(500)
    add(dk_file)
    assert not anything.called and MCP_TOKEN_RE.fullmatch(capsys.readouterr().out.strip())


@pytest.mark.parametrize("host", ["::1", "[::1]"])
def test_http_ipv6_host_binds_without_brackets(reg, dk_file, fake_uvicorn, host):
    add(dk_file)
    cli.main(["--transport", "http", "--host", host])
    assert fake_uvicorn["kw"]["host"] == "::1"
