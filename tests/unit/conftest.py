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


def seeded_me_cache(role: str = "manager", user_id: int = 3, key: str = "stdio"):
    """A `MeCache` that already holds the acting user, so tests need no `/me` route."""
    from deskapi_mcp.identity import CurrentUser
    from deskapi_mcp.limits import MeCache

    cache = MeCache()
    cache.put(key, CurrentUser(id=user_id, role=role, email="x@example.com", full_name="X"))
    return cache
