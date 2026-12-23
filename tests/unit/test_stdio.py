"""Starts the real server as a subprocess; DeskAPI is deliberately unreachable."""

import os
import subprocess
import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError

from .conftest import FAKE_TOKEN

BAD_FORMAT_TOKEN = "dk_notthecorrectlength-secretish"


def _params(env_extra: dict[str, str]) -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable, args=["-m", "deskapi_mcp"], env=env_extra)


async def test_stdio_unreachable_deskapi_lists_nothing_and_reports_it():
    """The list depends on the role from `/me`: without it the server gives a clear error,
    never an unfiltered list."""
    params = _params({"DESKAPI_URL": "http://127.0.0.1:1", "DESKAPI_TOKEN": FAKE_TOKEN})
    async with Client(params) as c:
        with pytest.raises(MCPError) as exc:
            await c.list_tools()
        r = await c.call_tool("whoami", {})
    assert "Could not check your DeskAPI role" in str(exc.value)
    assert "unreachable" in str(exc.value)
    assert r.is_error
    text = r.content[0].text
    assert "unreachable" in text
    assert FAKE_TOKEN not in text and FAKE_TOKEN not in str(exc.value)


def _run_cli(env_extra: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("DESKAPI_")}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "deskapi_mcp"],
        env=env,
        capture_output=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, b"DESKAPI_TOKEN is not set"),
        ({"DESKAPI_TOKEN": "${DESKAPI_TOKEN}"}, b"unexpanded variable"),
        ({"DESKAPI_TOKEN": BAD_FORMAT_TOKEN}, b"wrong format"),
        ({"DESKAPI_TOKEN": FAKE_TOKEN, "DESKAPI_URL": "http://ho st"}, b"DESKAPI_URL"),
    ],
)
def test_startup_config_errors(env, expected):
    r = _run_cli(env)
    assert r.returncode == 2
    assert r.stdout == b""
    assert expected in r.stderr
    assert BAD_FORMAT_TOKEN.encode() not in r.stderr
