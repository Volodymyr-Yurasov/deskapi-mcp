"""MCP-issued bearer tokens for the Streamable HTTP transport (PLAN §3.5).

A token is `mcp_` + 43 url-safe characters (`secrets.token_urlsafe(32)`). The registry
(`MCP_TOKENS_FILE`, JSON, mode 0600, git-ignored) stores only its sha256 and maps it to
one DeskAPI user through that user's own `dk_` token, which the server needs to call
DeskAPI on their behalf. The incoming `mcp_` token is never forwarded anywhere, and a
`dk_` token presented to the MCP server is refused like any unknown token (no passthrough).

The file is re-read whenever its inode, size, mtime or mode changes (one `stat` per HTTP
request), so `deskapi-mcp tokens revoke` takes effect on the next request without a
restart. A file that becomes unreadable, too permissive or invalid makes every token
fail (closed), with an error in the log. Nothing here logs or raises a token value.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import AccessToken
from pydantic import SecretStr

from deskapi_mcp.config import TOKEN_RE

logger = logging.getLogger("deskapi_mcp.auth")

MCP_TOKEN_PREFIX = "mcp_"
MCP_TOKEN_RE = re.compile(r"mcp_[A-Za-z0-9_-]{43}", re.ASCII)
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}", re.ASCII)
_ID_RE = re.compile(r"tok_[0-9a-f]{12}", re.ASCII)
_SHA_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.ASCII)
REGISTRY_VERSION = 1
SHARED_DIR = (
    "The directory of MCP_TOKENS_FILE is writable by group/others; use a private "
    "directory (chmod 700)."
)


class RegistryError(Exception):
    """The registry file is missing, too permissive or invalid. The message is safe to print
    (it never contains a token)."""


@dataclass(frozen=True)
class TokenEntry:
    id: str
    name: str
    token_sha256: str
    deskapi_token: SecretStr = field(repr=False)
    created_at: str
    revoked_at: str | None = None

    @property
    def active(self) -> bool:
        # A revoked entry keeps no DeskAPI token; an entry without one never maps to a user.
        return self.revoked_at is None and bool(self.deskapi_token.get_secret_value())

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "token_sha256": self.token_sha256,
            "deskapi_token": self.deskapi_token.get_secret_value(),
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
        }


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_mcp_token() -> str:
    return MCP_TOKEN_PREFIX + secrets.token_urlsafe(32)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- file access -----------------------------------------------------------------------------


def check_permissions(st: os.stat_result, parent: os.stat_result | None = None) -> None:
    """The file: regular, owned by root or us, no group/other bits. Its directory: not
    writable by group/others (someone else could swap the file)."""
    if not stat.S_ISREG(st.st_mode):
        raise RegistryError("MCP_TOKENS_FILE is not a regular file.")
    if st.st_uid not in (0, os.geteuid()):
        raise RegistryError(
            "MCP_TOKENS_FILE is owned by another user; it must belong to the user running "
            "the server (or root)."
        )
    if st.st_mode & 0o077:
        raise RegistryError(
            "MCP_TOKENS_FILE is readable or writable by group/others; run "
            "`chmod 600` on it (it holds DeskAPI tokens)."
        )
    if parent is not None and parent.st_mode & 0o022:
        raise RegistryError(SHARED_DIR)


def _parse_entry(raw: Any, n: int) -> TokenEntry:
    where = f"MCP_TOKENS_FILE: entry {n}"
    if not isinstance(raw, dict):
        raise RegistryError(f"{where} is not an object.")
    checks = {
        "id": _ID_RE,
        "name": NAME_RE,
        "token_sha256": _SHA_RE,
        "deskapi_token": TOKEN_RE,
        "created_at": _TIME_RE,
    }
    for key, pattern in checks.items():
        value = raw.get(key)
        if key == "deskapi_token" and value == "":
            continue  # blanked by `revoke_token`: the entry is inactive
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise RegistryError(f"{where} has a missing or invalid {key!r}.")
    revoked = raw.get("revoked_at")
    if revoked is not None and (not isinstance(revoked, str) or not _TIME_RE.fullmatch(revoked)):
        raise RegistryError(f"{where} has an invalid 'revoked_at'.")
    return TokenEntry(
        id=raw["id"],
        name=raw["name"],
        token_sha256=raw["token_sha256"],
        deskapi_token=SecretStr(raw["deskapi_token"]),
        created_at=raw["created_at"],
        revoked_at=revoked,
    )


def parse_registry(text: str) -> list[TokenEntry]:
    try:
        data = json.loads(text)
    except ValueError:
        raise RegistryError("MCP_TOKENS_FILE is not valid JSON.") from None
    if not isinstance(data, dict) or data.get("version") != REGISTRY_VERSION:
        raise RegistryError(f"MCP_TOKENS_FILE must be an object with version {REGISTRY_VERSION}.")
    tokens = data.get("tokens")
    if not isinstance(tokens, list):
        raise RegistryError("MCP_TOKENS_FILE must have a 'tokens' list.")
    entries = [_parse_entry(raw, n) for n, raw in enumerate(tokens, start=1)]
    for attr in ("id", "token_sha256"):
        values = [getattr(e, attr) for e in entries]
        if len(set(values)) != len(values):
            raise RegistryError(f"MCP_TOKENS_FILE has duplicate {attr!r} values.")
    active = [e.name for e in entries if e.active]
    if len(set(active)) != len(active):
        raise RegistryError("MCP_TOKENS_FILE has two active tokens with the same name.")
    return entries


def read_registry(path: Path) -> list[TokenEntry]:
    """Read and validate the registry; refuses a group/world-accessible file."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise RegistryError(
            "MCP_TOKENS_FILE does not exist. Create a token with `deskapi-mcp tokens add`."
        ) from None
    except OSError as exc:
        raise RegistryError(f"MCP_TOKENS_FILE cannot be opened ({type(exc).__name__}).") from None
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        try:
            parent = os.stat(path.parent)
        except OSError:
            raise RegistryError("The directory of MCP_TOKENS_FILE cannot be read.") from None
        check_permissions(os.fstat(fh.fileno()), parent)
        try:
            text = fh.read()
        except (OSError, UnicodeDecodeError):
            raise RegistryError("MCP_TOKENS_FILE cannot be read.") from None
    return parse_registry(text)


def write_registry(path: Path, entries: list[TokenEntry]) -> None:
    """Write atomically: a 0600 temp file in the same directory, fsync, `os.replace`."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Migration: registries written before revocation blanked the DeskAPI token may still
    # hold one in revoked entries; every write drops it.
    entries = [
        replace(e, deskapi_token=SecretStr("")) if e.revoked_at is not None else e for e in entries
    ]
    body = json.dumps(
        {"version": REGISTRY_VERSION, "tokens": [e.to_json() for e in entries]}, indent=2
    )
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Serialise CLI writers (read-modify-write) with a lock file next to the registry."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _check_location(path: Path) -> None:
    """Before any write: the directory (if it exists) must not be group/world-writable and
    an existing registry must pass the same checks as at startup."""
    try:
        parent = os.stat(path.parent)
    except FileNotFoundError:
        return  # created by us with 0700
    except OSError:
        raise RegistryError("The directory of MCP_TOKENS_FILE cannot be read.") from None
    if parent.st_mode & 0o022:
        raise RegistryError(SHARED_DIR)
    if path.exists() or path.is_symlink():
        read_registry(path)


def add_token(path: Path, name: str, deskapi_token: str) -> tuple[TokenEntry, str]:
    """Issue a new `mcp_` token for `deskapi_token`. Returns the entry and the token (shown
    once; only its hash is stored)."""
    if not NAME_RE.fullmatch(name):
        raise RegistryError(
            "The name must be 1-64 characters: letters, digits and . _ @ - "
            "(starting with a letter or digit)."
        )
    if not TOKEN_RE.fullmatch(deskapi_token):
        raise RegistryError(
            "The DeskAPI token has the wrong format: expected 'dk_' + 43 characters."
        )
    _check_location(path)
    with _locked(path):
        entries = read_registry(path) if path.exists() else []
        if any(e.name == name and e.active for e in entries):
            raise RegistryError(f"An active token named {name!r} already exists.")
        ids = {e.id for e in entries}
        token_id = f"tok_{secrets.token_hex(6)}"
        while token_id in ids:
            token_id = f"tok_{secrets.token_hex(6)}"
        token = new_mcp_token()
        entry = TokenEntry(
            id=token_id,
            name=name,
            token_sha256=hash_token(token),
            deskapi_token=SecretStr(deskapi_token),
            created_at=_now(),
        )
        write_registry(path, [*entries, entry])
    return entry, token


def revoke_token(path: Path, *, token_id: str | None = None, name: str | None = None) -> TokenEntry:
    if (token_id is None) == (name is None):
        raise RegistryError("Give exactly one of --id and --name.")
    _check_location(path)
    with _locked(path):
        entries = read_registry(path)
        matches = [
            i
            for i, e in enumerate(entries)
            if e.active and (e.id == token_id if token_id is not None else e.name == name)
        ]
        if not matches:
            raise RegistryError("No active token matches.")
        index = matches[0]
        # Keep id, name, hash and time for the record; drop the DeskAPI token, so a
        # revoked entry (or a copy of the file) never holds a usable credential.
        entries[index] = replace(entries[index], revoked_at=_now(), deskapi_token=SecretStr(""))
        write_registry(path, entries)
    return entries[index]


# --- verification ----------------------------------------------------------------------------


class TokenRegistry:
    """In-memory view of the registry file, refreshed when the file changes."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._signature: tuple[int, ...] | None = None
        self._by_hash: dict[str, TokenEntry] = {}
        entries = read_registry(self.path)  # startup: a bad file is fatal (RegistryError)
        self._install(entries, self._stat_signature())

    def _stat_signature(self) -> tuple[int, ...] | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_ino, st.st_dev, st.st_size, st.st_mtime_ns, st.st_mode)

    def _install(self, entries: list[TokenEntry], signature: tuple[int, ...] | None) -> None:
        self._by_hash = {e.token_sha256: e for e in entries}
        self._signature = signature

    def refresh(self) -> None:
        signature = self._stat_signature()
        if signature is not None and signature == self._signature:
            return
        try:
            entries = read_registry(self.path)
        except RegistryError as exc:
            if signature != self._signature or self._by_hash:
                logger.error("Token registry unusable, refusing every token: %s", exc)
            self._install([], signature)
            return
        logger.info("Token registry reloaded (%d active)", sum(e.active for e in entries))
        self._install(entries, signature)

    def lookup(self, token: str) -> tuple[TokenEntry | None, str]:
        """`(entry, "ok")` for an active token, else `(None, reason)`; `reason` is safe to log."""
        if not MCP_TOKEN_RE.fullmatch(token):
            return None, "not an mcp_ token"
        self.refresh()
        digest = hash_token(token)
        entry = self._by_hash.get(digest)
        if entry is None or not hmac.compare_digest(entry.token_sha256, digest):
            return None, "unknown token"
        if entry.revoked_at is not None:
            return None, f"revoked token {entry.id}"
        if not entry.active:  # no DeskAPI token, e.g. a hand-edited entry
            return None, f"disabled token {entry.id}"
        return entry, "ok"

    def active_count(self) -> int:
        return sum(e.active for e in self._by_hash.values())


class MappedAccessToken(AccessToken):
    """A verified `mcp_` token. `token` is a placeholder: the raw bearer is not kept."""

    token_id: str
    token_name: str
    deskapi_token: SecretStr


class RegistryTokenVerifier:
    """The SDK's `TokenVerifier` for our registry: a valid token maps to its DeskAPI user."""

    def __init__(self, registry: TokenRegistry):
        self.registry = registry

    async def verify_token(self, token: str) -> AccessToken | None:
        entry, reason = self.registry.lookup(token)
        if entry is None:
            logger.info("Rejected a bearer token: %s", reason)
            return None
        return MappedAccessToken(
            token="[redacted]",
            client_id=entry.id,
            subject=entry.id,
            scopes=[],
            token_id=entry.id,
            token_name=entry.name,
            deskapi_token=entry.deskapi_token,
        )
