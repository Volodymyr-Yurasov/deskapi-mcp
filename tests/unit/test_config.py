import os

import pytest

from deskapi_mcp.config import ConfigError, Settings, insecure_url_warning, load_settings

from .conftest import FAKE_TOKEN


def test_valid_settings_and_defaults():
    s = load_settings({"DESKAPI_TOKEN": FAKE_TOKEN})
    assert s.deskapi_url == "http://127.0.0.1:8010"
    assert s.deskapi_token.get_secret_value() == FAKE_TOKEN
    assert s.connect_timeout > 0
    assert s.request_timeout >= s.connect_timeout


def test_url_override_strips_trailing_slash():
    s = load_settings({"DESKAPI_TOKEN": FAKE_TOKEN, "DESKAPI_URL": "http://x.test:9/"})
    assert s.deskapi_url == "http://x.test:9"


def test_timeouts_from_env():
    s = load_settings(
        {
            "DESKAPI_TOKEN": FAKE_TOKEN,
            "DESKAPI_CONNECT_TIMEOUT": "1.5",
            "DESKAPI_REQUEST_TIMEOUT": "7",
        }
    )
    assert (s.connect_timeout, s.request_timeout) == (1.5, 7.0)


def test_missing_token_is_clear():
    with pytest.raises(ConfigError, match="DESKAPI_TOKEN is not set"):
        load_settings({})


def test_empty_token_is_missing():
    with pytest.raises(ConfigError, match="DESKAPI_TOKEN is not set"):
        load_settings({"DESKAPI_TOKEN": "  "})


def test_unexpanded_variable_is_clear():
    with pytest.raises(ConfigError, match=r"unexpanded variable"):
        load_settings({"DESKAPI_TOKEN": "${DESKAPI_TOKEN}"})


@pytest.mark.parametrize("bad", ["abc", "dk_short", "dk_" + "!" * 43, "xx_" + "a" * 43])
def test_bad_format_never_leaks_value(bad):
    with pytest.raises(ConfigError, match="format") as exc:
        load_settings({"DESKAPI_TOKEN": bad})
    assert bad not in str(exc.value)
    assert bad not in repr(exc.value)


@pytest.mark.parametrize("bad", ["ftp://x", "not a url", ""])
def test_bad_url(bad):
    with pytest.raises(ConfigError, match="DESKAPI_URL"):
        load_settings({"DESKAPI_TOKEN": FAKE_TOKEN, "DESKAPI_URL": bad})


def test_token_not_in_repr_or_str():
    s = Settings(DESKAPI_TOKEN=FAKE_TOKEN)
    assert FAKE_TOKEN not in repr(s)
    assert FAKE_TOKEN not in str(s)
    assert FAKE_TOKEN not in s.model_dump_json()


@pytest.mark.parametrize(
    "url",
    [
        "http://user:pw-secret@host.test",
        "http://user@host.test",
        "http://host.test/?a=1",
        "http://host.test/#frag",
        "http://host.test:notaport",
        "http://ho st",
        "http://host\r\n.test",
        "http://",
    ],
)
def test_url_rejects_userinfo_query_fragment(url):
    with pytest.raises(ConfigError, match="DESKAPI_URL") as exc:
        load_settings({"DESKAPI_TOKEN": FAKE_TOKEN, "DESKAPI_URL": url})
    assert "pw-secret" not in str(exc.value)
    assert "user" not in str(exc.value).replace("user:password@", "")


@pytest.mark.parametrize("name", ["DESKAPI_CONNECT_TIMEOUT", "DESKAPI_REQUEST_TIMEOUT"])
@pytest.mark.parametrize("bad", ["0", "-1", "inf", "nan"])
def test_timeouts_reject_bad_values(name, bad):
    with pytest.raises(ConfigError, match=name):
        load_settings({"DESKAPI_TOKEN": FAKE_TOKEN, name: bad})


@pytest.mark.parametrize(
    ("url", "warns"),
    [
        ("http://127.0.0.1:8010", False),
        ("http://localhost:8010", False),
        ("http://127.0.0.2:8010", False),
        ("http://127.evil.com", True),
        ("http://[::1]:8010", False),
        ("https://deskapi.example.com", False),
        ("http://deskapi.example.com", True),
        ("http://10.0.0.5:8010", True),
    ],
)
def test_insecure_url_warning(url, warns):
    s = load_settings({"DESKAPI_TOKEN": FAKE_TOKEN, "DESKAPI_URL": url})
    assert (insecure_url_warning(s) is not None) is warns


def test_refund_rate_limit_default_and_env():
    assert load_settings({"DESKAPI_TOKEN": FAKE_TOKEN}).refund_rate_limit == 5
    s = load_settings({"DESKAPI_TOKEN": FAKE_TOKEN, "MCP_REFUND_RATE_LIMIT": "2"})
    assert s.refund_rate_limit == 2


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1001"])
def test_refund_rate_limit_invalid(value):
    with pytest.raises(ConfigError, match="MCP_REFUND_RATE_LIMIT"):
        load_settings({"DESKAPI_TOKEN": FAKE_TOKEN, "MCP_REFUND_RATE_LIMIT": value})


def test_http_mode_drops_deskapi_token():
    s = load_settings({"DESKAPI_TOKEN": FAKE_TOKEN}, transport="http")
    assert s.deskapi_token.get_secret_value() == "" and s.transport == "http"


async def test_http_mode_client_never_sends_without_a_token():
    from deskapi_mcp.client import DeskAPIClient

    s = load_settings({"DESKAPI_TOKEN": FAKE_TOKEN}, transport="http")
    async with DeskAPIClient(s) as client:
        with pytest.raises(ValueError, match="no DeskAPI token"):
            await client.get("/api/v1/me", token=None)


@pytest.mark.parametrize(
    ("value", "bind", "url"),
    [
        ("127.0.0.1", "127.0.0.1", "127.0.0.1"),
        ("::1", "::1", "[::1]"),
        ("[::1]", "::1", "[::1]"),
        ("0.0.0.0", "0.0.0.0", "0.0.0.0"),
        ("deskapi-mcp", "deskapi-mcp", "deskapi-mcp"),
    ],
)
def test_mcp_host_forms(value, bind, url):
    s = load_settings({"MCP_HOST": value}, transport="http")
    assert (s.mcp_host, s.mcp_host_for_url) == (bind, url)


@pytest.mark.parametrize("value", ["[deskapi]", "::zz", "a b", "[::1", ""])
def test_mcp_host_rejected(value):
    with pytest.raises(ConfigError, match="MCP_HOST"):
        load_settings({"MCP_HOST": value}, transport="http")


@pytest.mark.parametrize("name", ["MCP_ALLOWED_ORIGINS", "MCP_ALLOWED_HOSTS"])
@pytest.mark.parametrize("value", ["", " ", ","])
def test_empty_allowed_lists_from_the_process_environment(monkeypatch, name, value):
    """Compose passes `${MCP_ALLOWED_ORIGINS:-}` as an empty variable: that means none,
    not a JSON parse error from the settings source."""
    monkeypatch.setenv(name, value)
    s = load_settings({name: value}, transport="http")
    assert s.mcp_allowed_origins == () and s.mcp_allowed_hosts == ()


def test_allowed_hosts_from_the_process_environment(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "deskapi-mcp:8765, mcp.example.com:*")
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "https://app.example.com")
    s = load_settings(dict(os.environ), transport="http")
    assert s.mcp_allowed_hosts == ("deskapi-mcp:8765", "mcp.example.com:*")
    assert s.mcp_allowed_origins == ("https://app.example.com",)


def test_bad_allowed_hosts_from_the_process_environment_is_a_clear_error(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "not a host")
    with pytest.raises(ConfigError, match="MCP_ALLOWED_HOSTS must be"):
        load_settings(dict(os.environ), transport="http")


def test_load_settings_uses_only_the_given_mapping(monkeypatch):
    """The CLI passes os.environ explicitly; anything else in the process environment must
    not leak in (a malformed DESKAPI_TOKEN, stray MCP_* values)."""
    monkeypatch.setenv("DESKAPI_TOKEN", "dk_malformed")
    monkeypatch.setenv("MCP_PORT", "not-a-port")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "not a host")
    monkeypatch.setenv("DESKAPI_URL", "ftp://elsewhere")
    s = load_settings({"DESKAPI_TOKEN": FAKE_TOKEN})
    assert s.deskapi_token.get_secret_value() == FAKE_TOKEN
    assert s.mcp_port == 8765 and s.mcp_allowed_hosts == ()
    assert s.deskapi_url == "http://127.0.0.1:8010"


def test_http_mode_drops_deskapi_token_even_with_a_bad_one_in_the_process_env(monkeypatch):
    monkeypatch.setenv("DESKAPI_TOKEN", "${DESKAPI_TOKEN}")
    s = load_settings(dict(os.environ), transport="http")
    assert s.deskapi_token.get_secret_value() == ""
    s = load_settings({}, transport="http")
    assert s.deskapi_token.get_secret_value() == ""


def test_stdio_mode_does_not_read_the_process_env_behind_the_mapping(monkeypatch):
    monkeypatch.setenv("DESKAPI_TOKEN", FAKE_TOKEN)
    with pytest.raises(ConfigError, match="DESKAPI_TOKEN is not set"):
        load_settings({})
