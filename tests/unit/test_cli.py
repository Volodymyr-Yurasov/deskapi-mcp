import pytest

from deskapi_mcp.cli import build_parser, main


def test_default_transport_is_stdio():
    assert build_parser().parse_args([]).transport == "stdio"


def test_http_not_yet_supported():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--transport", "http"])


def test_startup_error_goes_to_stderr_exit_2(monkeypatch, capsys):
    monkeypatch.delenv("DESKAPI_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert "DESKAPI_TOKEN is not set" in out.err
