"""MCP token registry (C6): format, hashing, permissions, atomic writes, reload, revocation."""

import json
import logging
import os
import stat

import pytest

from deskapi_mcp import auth
from deskapi_mcp.auth import (
    MCP_TOKEN_RE,
    MappedAccessToken,
    RegistryError,
    RegistryTokenVerifier,
    TokenRegistry,
    add_token,
    hash_token,
    new_mcp_token,
    read_registry,
    revoke_token,
)

DK_A = "dk_" + "a" * 43
DK_B = "dk_" + "b" * 43


@pytest.fixture
def path(tmp_path):
    return tmp_path / "reg" / "mcp_tokens.json"


def test_new_token_format():
    tokens = {new_mcp_token() for _ in range(50)}
    assert len(tokens) == 50
    assert all(MCP_TOKEN_RE.fullmatch(t) and len(t) == 47 for t in tokens)


def test_add_stores_only_the_hash_with_0600(path):
    entry, token = add_token(path, "alice@example.com", DK_A)
    text = path.read_text()
    assert token not in text
    assert hash_token(token) in text and entry.token_sha256 == hash_token(token)
    assert DK_A in text  # needed to call DeskAPI as this user
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    data = json.loads(text)
    assert data["version"] == 1
    assert set(data["tokens"][0]) == {
        "id",
        "name",
        "token_sha256",
        "deskapi_token",
        "created_at",
        "revoked_at",
    }
    assert "deskapi_token" not in repr(entry) and DK_A not in repr(entry)


def test_atomic_write_leaves_old_file_on_failure(path, monkeypatch):
    add_token(path, "alice", DK_A)
    before = path.read_bytes()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(auth.os, "replace", boom)
    with pytest.raises(OSError):
        add_token(path, "bob", DK_B)
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name, path.name + ".lock"]


def test_duplicate_active_name_refused_but_reusable_after_revoke(path):
    add_token(path, "alice", DK_A)
    with pytest.raises(RegistryError, match="already exists"):
        add_token(path, "alice", DK_B)
    revoke_token(path, name="alice")
    add_token(path, "alice", DK_B)
    assert [e.active for e in read_registry(path)] == [False, True]


@pytest.mark.parametrize("name", ["", "-x", "a b", "x" * 65, "é", "a/b"])
def test_bad_names(path, name):
    with pytest.raises(RegistryError, match="name"):
        add_token(path, name, DK_A)


@pytest.mark.parametrize("dk", ["", "dk_short", "mcp_" + "a" * 43, DK_A + "x"])
def test_bad_deskapi_token(path, dk):
    with pytest.raises(RegistryError) as exc:
        add_token(path, "alice", dk)
    assert "wrong format" in str(exc.value) and (not dk or dk not in str(exc.value))


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o602])
def test_permissive_file_refused(path, mode):
    add_token(path, "alice", DK_A)
    os.chmod(path, mode)
    with pytest.raises(RegistryError, match="chmod 600"):
        TokenRegistry(path)


def test_missing_file_refused(path):
    with pytest.raises(RegistryError, match="does not exist"):
        TokenRegistry(path)


def test_symlink_refused(path, tmp_path):
    add_token(path, "alice", DK_A)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(RegistryError):
        TokenRegistry(link)


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "[]",
        '{"version": 2, "tokens": []}',
        '{"version": 1}',
        '{"version": 1, "tokens": [1]}',
        '{"version": 1, "tokens": [{"id": "tok_000000000000"}]}',
    ],
)
def test_invalid_registry_refused(path, body):
    path.parent.mkdir(parents=True)
    path.write_text(body)
    os.chmod(path, 0o600)
    with pytest.raises(RegistryError):
        TokenRegistry(path)


def test_invalid_entry_error_does_not_echo_values(path):
    entry, _ = add_token(path, "alice", DK_A)
    data = json.loads(path.read_text())
    data["tokens"][0]["deskapi_token"] = "dk_leaky-secret"
    path.write_text(json.dumps(data))
    with pytest.raises(RegistryError) as exc:
        TokenRegistry(path)
    assert "deskapi_token" in str(exc.value) and "leaky" not in str(exc.value)


def test_lookup_ok_unknown_malformed_and_dk(path):
    entry, token = add_token(path, "alice", DK_A)
    reg = TokenRegistry(path)
    found, reason = reg.lookup(token)
    assert found == entry and reason == "ok"
    assert reg.lookup(new_mcp_token()) == (None, "unknown token")
    for bad in ["", token[:-1], token + "x", DK_A, "Bearer " + token, token.upper()]:
        assert reg.lookup(bad)[0] is None


def test_revocation_takes_effect_on_next_lookup(path):
    entry, token = add_token(path, "alice", DK_A)
    _, other = add_token(path, "bob", DK_B)
    reg = TokenRegistry(path)
    assert reg.lookup(token)[0] is not None
    revoke_token(path, token_id=entry.id)
    found, reason = reg.lookup(token)
    assert found is None and reason == f"revoked token {entry.id}"
    assert reg.lookup(other)[0] is not None


def test_new_token_visible_without_restart(path):
    add_token(path, "alice", DK_A)
    reg = TokenRegistry(path)
    _, token = add_token(path, "bob", DK_B)
    assert reg.lookup(token)[0].name == "bob"


def test_registry_going_bad_fails_closed(path, caplog):
    _, token = add_token(path, "alice", DK_A)
    reg = TokenRegistry(path)
    os.chmod(path, 0o644)
    with caplog.at_level(logging.ERROR, logger="deskapi_mcp.auth"):
        assert reg.lookup(token)[0] is None
    assert "refusing every token" in caplog.text
    os.chmod(path, 0o600)
    assert reg.lookup(token)[0] is not None
    path.unlink()
    assert reg.lookup(token)[0] is None


def test_revoke_requires_exactly_one_selector_and_a_match(path):
    add_token(path, "alice", DK_A)
    with pytest.raises(RegistryError, match="exactly one"):
        revoke_token(path)
    with pytest.raises(RegistryError, match="exactly one"):
        revoke_token(path, token_id="x", name="y")
    with pytest.raises(RegistryError, match="No active token"):
        revoke_token(path, name="nobody")


async def test_verifier_maps_and_never_keeps_the_raw_token(path, caplog):
    entry, token = add_token(path, "alice", DK_A)
    verifier = RegistryTokenVerifier(TokenRegistry(path))
    with caplog.at_level(logging.DEBUG):
        access = await verifier.verify_token(token)
        assert await verifier.verify_token(DK_A) is None
        assert await verifier.verify_token(new_mcp_token()) is None
    assert isinstance(access, MappedAccessToken)
    assert access.token_id == entry.id and access.client_id == entry.id
    assert access.deskapi_token.get_secret_value() == DK_A
    assert token not in access.model_dump_json() and token not in repr(access)
    assert DK_A not in repr(access) and DK_A not in str(access)
    assert token not in caplog.text and DK_A not in caplog.text
    assert "Rejected a bearer token: not an mcp_ token" in caplog.text


def test_registry_owned_by_another_user_refused(path, monkeypatch):
    add_token(path, "alice", DK_A)
    uid = path.stat().st_uid
    if uid == 0:
        pytest.skip("running as root")
    monkeypatch.setattr(auth.os, "geteuid", lambda: uid + 1)
    with pytest.raises(RegistryError, match="owned by another user"):
        TokenRegistry(path)


@pytest.mark.parametrize("mode", [0o777, 0o770, 0o702, 0o1777])
def test_registry_in_shared_writable_directory_refused(path, mode):
    add_token(path, "alice", DK_A)
    os.chmod(path.parent, mode)
    try:
        with pytest.raises(RegistryError, match="directory"):
            TokenRegistry(path)
    finally:
        os.chmod(path.parent, 0o700)


def test_registry_in_readable_directory_ok(path):
    add_token(path, "alice", DK_A)
    os.chmod(path.parent, 0o755)
    TokenRegistry(path)


@pytest.mark.parametrize("mode", [0o777, 0o770, 0o702])
def test_first_add_into_shared_directory_refused_before_writing(tmp_path, mode):
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, mode)
    target = shared / "mcp_tokens.json"
    try:
        with pytest.raises(RegistryError, match="directory"):
            add_token(target, "alice", DK_A)
        assert list(shared.iterdir()) == []  # no registry, no lock file, no temp file
    finally:
        os.chmod(shared, 0o700)


def test_add_and_revoke_refuse_an_existing_bad_file_before_writing(path):
    add_token(path, "alice", DK_A)
    os.chmod(path, 0o644)
    before = path.read_bytes()
    with pytest.raises(RegistryError, match="chmod 600"):
        add_token(path, "bob", DK_B)
    with pytest.raises(RegistryError, match="chmod 600"):
        revoke_token(path, name="alice")
    assert path.read_bytes() == before


def test_revoke_in_shared_directory_refused(path):
    add_token(path, "alice", DK_A)
    os.chmod(path.parent, 0o777)
    try:
        with pytest.raises(RegistryError, match="directory"):
            revoke_token(path, name="alice")
    finally:
        os.chmod(path.parent, 0o700)


def _registry_without_lock(path):
    """A valid registry written directly (no lock file yet)."""
    from deskapi_mcp.auth import TokenEntry, write_registry

    entry = TokenEntry(
        id="tok_0123456789ab",
        name="alice",
        token_sha256=hash_token(new_mcp_token()),
        deskapi_token=auth.SecretStr(DK_A),
        created_at="2026-12-23T10:00:00Z",
    )
    write_registry(path, [entry])
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]


@pytest.mark.parametrize("op", ["add", "revoke"])
@pytest.mark.parametrize("bad", ["file_0644", "shared_dir"])
def test_refused_before_any_lock_or_temp_file(path, op, bad):
    _registry_without_lock(path)
    before = path.read_bytes()
    if bad == "file_0644":
        os.chmod(path, 0o644)
    else:
        os.chmod(path.parent, 0o777)
    try:
        with pytest.raises(RegistryError, match="chmod 600" if bad == "file_0644" else "directory"):
            if op == "add":
                add_token(path, "bob", DK_B)
            else:
                revoke_token(path, name="alice")
        assert sorted(p.name for p in path.parent.iterdir()) == [path.name]  # no .lock, no tmp
        assert path.read_bytes() == before
    finally:
        os.chmod(path.parent, 0o700)


# --- revoked entries hold no DeskAPI token (C7 review) ---------------------------------------


def test_revoke_blanks_the_deskapi_token_on_disk(path):
    entry, token = add_token(path, "alice", DK_A)
    add_token(path, "bob", DK_B)
    revoked = revoke_token(path, token_id=entry.id)
    assert revoked.deskapi_token.get_secret_value() == ""
    text = path.read_text()
    assert DK_A not in text and DK_B in text
    raw = {e["id"]: e for e in json.loads(text)["tokens"]}[entry.id]
    assert raw["deskapi_token"] == ""
    assert raw["token_sha256"] == hash_token(token) and raw["name"] == "alice"
    assert raw["revoked_at"] is not None
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    (reread,) = [e for e in read_registry(path) if e.id == entry.id]
    assert not reread.active


async def test_blanked_entry_is_refused_even_without_revoked_at(path, caplog):
    """A hand-edited entry with no DeskAPI token can never map to a user."""
    entry, token = add_token(path, "alice", DK_A)
    data = json.loads(path.read_text())
    data["tokens"][0]["deskapi_token"] = ""
    path.write_text(json.dumps(data))
    os.chmod(path, 0o600)
    reg = TokenRegistry(path)
    assert reg.active_count() == 0
    found, reason = reg.lookup(token)
    assert found is None and reason == f"disabled token {entry.id}"
    with caplog.at_level(logging.INFO, logger="deskapi_mcp.auth"):
        assert await RegistryTokenVerifier(reg).verify_token(token) is None
    assert f"Rejected a bearer token: disabled token {entry.id}" in caplog.text
    assert "revoked token" not in caplog.text and DK_A not in caplog.text


def test_blank_deskapi_token_does_not_block_a_new_token_with_that_name(path):
    entry, _ = add_token(path, "alice", DK_A)
    revoke_token(path, token_id=entry.id)
    new, token = add_token(path, "alice", DK_B)
    assert TokenRegistry(path).lookup(token)[0] == new


def test_malformed_nonblank_deskapi_token_still_invalid(path):
    add_token(path, "alice", DK_A)
    data = json.loads(path.read_text())
    data["tokens"][0]["deskapi_token"] = "dk_short"
    path.write_text(json.dumps(data))
    os.chmod(path, 0o600)
    with pytest.raises(RegistryError, match="deskapi_token"):
        read_registry(path)


def _rewrite(path, mutate):
    data = json.loads(path.read_text())
    mutate(data["tokens"])
    path.write_text(json.dumps(data))
    os.chmod(path, 0o600)


@pytest.mark.parametrize("op", ["add", "revoke"])
def test_writes_blank_tokens_left_in_older_revoked_entries(path, op):
    """A registry written before revocation blanked tokens: the next write migrates it."""
    old, _ = add_token(path, "old", DK_A)
    keep, _ = add_token(path, "keep", DK_B)

    def mark_revoked(tokens):
        tokens[0]["revoked_at"] = "2026-01-01T00:00:00Z"  # still holds DK_A

    _rewrite(path, mark_revoked)
    assert DK_A in path.read_text()
    if op == "add":
        add_token(path, "new", DK_B)
    else:
        revoke_token(path, token_id=keep.id)
    raw = {e["id"]: e for e in json.loads(path.read_text())["tokens"]}
    assert raw[old.id]["deskapi_token"] == "" and raw[old.id]["revoked_at"] is not None
    assert DK_A not in path.read_text()


def test_lookup_logs_disabled_for_a_blank_entry_without_revoked_at(path, caplog):
    entry, token = add_token(path, "alice", DK_A)
    _rewrite(path, lambda tokens: tokens[0].update(deskapi_token=""))
    reg = TokenRegistry(path)
    found, reason = reg.lookup(token)
    assert found is None and reason == f"disabled token {entry.id}"
    other, other_token = add_token(path, "bob", DK_B)
    revoke_token(path, token_id=other.id)
    assert reg.lookup(other_token)[1] == f"revoked token {other.id}"
