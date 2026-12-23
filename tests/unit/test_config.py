import pytest

from deskapi_mcp.config import ConfigError, Settings, load_settings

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
