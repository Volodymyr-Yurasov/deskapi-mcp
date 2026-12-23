"""Starts the real server as a subprocess; DeskAPI is deliberately unreachable."""

import os
import subprocess
import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from .conftest import FAKE_TOKEN

BAD_FORMAT_TOKEN = "dk_notthecorrectlength-secretish"


def _params(env_extra: dict[str, str]) -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable, args=["-m", "deskapi_mcp"], env=env_extra)


async def test_stdio_lists_whoami_and_reports_unreachable():
    params = _params({"DESKAPI_URL": "http://127.0.0.1:1", "DESKAPI_TOKEN": FAKE_TOKEN})
    async with Client(params) as c:
        tools = (await c.list_tools()).tools
        assert "whoami" in [t.name for t in tools]
        r = await c.call_tool("whoami", {})
    assert r.is_error
    text = r.content[0].text
    assert "unreachable" in text
    assert FAKE_TOKEN not in text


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
