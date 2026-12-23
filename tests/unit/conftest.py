import pytest

# Fake token with the real format (dk_ + 43 url-safe chars). Not a real credential.
FAKE_TOKEN = "dk_" + "A1b2C3d4E5" * 4 + "xyz"
BASE_URL = "http://deskapi.test"


@pytest.fixture
def fake_token() -> str:
    return FAKE_TOKEN


@pytest.fixture
def settings():
    from deskapi_mcp.config import Settings

    return Settings(DESKAPI_URL=BASE_URL, DESKAPI_TOKEN=FAKE_TOKEN)
