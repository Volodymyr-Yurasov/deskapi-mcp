import logging

import pytest

import deskapi_mcp.server
from deskapi_mcp.cli import build_parser, main


def test_default_transport_is_stdio():
    assert build_parser().parse_args([]).transport == "stdio"


def test_http_transport_and_bind_options():
    args = build_parser().parse_args(["--transport", "http", "--host", "0.0.0.0", "--port", "9"])
    assert (args.transport, args.host, args.port) == ("http", "0.0.0.0", 9)


@pytest.mark.parametrize("port", ["0", "65536", "x"])
def test_bad_port_rejected(port):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--transport", "http", "--port", port])


def test_startup_error_goes_to_stderr_exit_2(monkeypatch, capsys):
    monkeypatch.delenv("DESKAPI_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "DESKAPI_TOKEN is not set" in out.err


def test_main_wires_config_and_runs_stdio(monkeypatch):
    from .conftest import FAKE_TOKEN

    monkeypatch.setenv("DESKAPI_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("DESKAPI_URL", "http://deskapi.test")
    seen = {}

    class FakeServer:
        def run(self, transport):
            seen["transport"] = transport

    def fake_create(settings):
        seen["url"] = settings.deskapi_url
        return FakeServer()

    monkeypatch.setattr(deskapi_mcp.server, "create_server", fake_create)
    main([])
    assert seen == {"url": "http://deskapi.test", "transport": "stdio"}


def test_main_warns_on_insecure_remote_url(monkeypatch, caplog):
    from .conftest import FAKE_TOKEN

    monkeypatch.setenv("DESKAPI_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("DESKAPI_URL", "http://deskapi.example.com")

    class FakeServer:
        def run(self, transport):
            pass

    monkeypatch.setattr(deskapi_mcp.server, "create_server", lambda s: FakeServer())
    with caplog.at_level(logging.WARNING, logger="deskapi_mcp"):
        main([])
    assert "plain http" in caplog.text
    assert FAKE_TOKEN not in caplog.text
