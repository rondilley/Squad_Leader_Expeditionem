"""The keys of the players: one store on the collector, one file for each player.

The store is a JSON file with the secret of each key, because the collector must make the
same HMAC. Its name ends in `.key.txt` (`collect_keys.key.txt`), so it is not recorded in the
tree. A player file is one line, `<name> <secret in hex>`, as `collect.key.txt` next to the
game or in the player's data directory.

A key that is revoked stays in the store, so the index of the games keeps its name.

The collector also has a key pair of its own (`wire`, protocol 2). The private key is one line,
`sl-collect-server <hex>`, in `collector_server.key.txt` on the collector only. The public
key goes into the game (`settings.collector_public_key`).
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from slcollect.wire import new_private_key, public_of, valid_key_name

STORE_FORMAT = "sl-collect-keys"
PLAYER_FILE = "collect.key.txt"
SERVER_FILE = "collector_server.key.txt"
SERVER_TAG = "sl-collect-server"


class KeyStoreError(ValueError):
    """A key store or a key file that cannot be read, or a key that is not valid."""


@dataclass(frozen=True)
class PlayerKey:
    name: str
    secret: bytes


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_store(path: str | Path) -> dict[str, dict[str, Any]]:
    """The keys of the store by name. A store that does not exist has no key."""
    source = Path(path)
    if not source.exists():
        return {}
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise KeyStoreError(f"cannot read the key store {source}: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != STORE_FORMAT or not isinstance(data.get("keys"), dict):
        raise KeyStoreError(f"{source} is not a {STORE_FORMAT} store")
    return data["keys"]


def _write_store(path: Path, keys: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    _write_private(temporary, json.dumps({"format": STORE_FORMAT, "keys": keys}, indent=1, sort_keys=True))
    os.replace(temporary, path)


def _write_private(path: Path, text: str) -> None:
    """Write a file that only its owner can read (mode 600 on Linux)."""
    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)


def add_key(path: str | Path, name: str) -> PlayerKey:
    """A new key in the store. A name that is in the store already is an error."""
    if not valid_key_name(name):
        raise KeyStoreError(f"a key name has 1 to 64 of the characters a-z 0-9 - _ . and not {name!r}")
    store = Path(path)
    keys = load_store(store)
    if name in keys:
        raise KeyStoreError(f"the store has a key {name!r} already")
    secret = secrets.token_hex(32)
    keys[name] = {"secret": secret, "created": _now(), "revoked": False}
    _write_store(store, keys)
    return PlayerKey(name, bytes.fromhex(secret))


def revoke_key(path: str | Path, name: str) -> None:
    store = Path(path)
    keys = load_store(store)
    if name not in keys:
        raise KeyStoreError(f"the store has no key {name!r}")
    keys[name]["revoked"] = True
    keys[name]["revoked_at"] = _now()
    _write_store(store, keys)


# The limits that one key can have in its "limits" object (`sl-cli collect key limits`). A key
# with no "limits" has the defaults of the collector. Only a test key has other limits.
LIMIT_NAMES = ("rate", "concurrent", "quota_mb", "unverified_mb")


def key_limits(keys: dict[str, dict[str, Any]], name: str) -> dict[str, int]:
    """The limits of a key that differ from the defaults: positive integers by name."""
    entry = keys.get(name)
    limits = entry.get("limits") if isinstance(entry, dict) else None
    if not isinstance(limits, dict):
        return {}
    return {k: v for k, v in limits.items() if k in LIMIT_NAMES and isinstance(v, int) and not isinstance(v, bool) and v > 0}


def set_limits(path: str | Path, name: str, limits: dict[str, int]) -> None:
    """Set the limits of a key. An empty object gives the key the defaults again."""
    store = Path(path)
    keys = load_store(store)
    if name not in keys:
        raise KeyStoreError(f"the store has no key {name!r}")
    bad = [k for k, v in limits.items() if k not in LIMIT_NAMES or not isinstance(v, int) or v <= 0]
    if bad:
        raise KeyStoreError(f"the limits {bad} are not positive integers of {LIMIT_NAMES}")
    if limits:
        keys[name]["limits"] = dict(limits)
    else:
        keys[name].pop("limits", None)
    _write_store(store, keys)


def active_secret(keys: dict[str, dict[str, Any]], name: str) -> bytes | None:
    """The secret of a key that is in the store and not revoked, or None."""
    entry = keys.get(name)
    if not isinstance(entry, dict) or entry.get("revoked"):
        return None
    try:
        return bytes.fromhex(str(entry["secret"]))
    except (KeyError, ValueError):
        return None


def write_player_file(path: str | Path, key: PlayerKey) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_private(target, f"{key.name} {key.secret.hex()}\n")
    return target


def read_player_file(path: str | Path) -> PlayerKey:
    source = Path(path)
    try:
        first = source.read_text(encoding="ascii").strip().splitlines()[0]
    except (OSError, IndexError, UnicodeDecodeError) as exc:
        raise KeyStoreError(f"cannot read the key file {source}: {exc}") from exc
    parts = first.split()
    if len(parts) != 2 or not valid_key_name(parts[0]):
        raise KeyStoreError(f"the key file {source} is not one line '<name> <secret>'")
    try:
        secret = bytes.fromhex(parts[1])
    except ValueError as exc:
        raise KeyStoreError(f"the secret of the key file {source} is not hex") from exc
    if len(secret) < 16:
        raise KeyStoreError(f"the secret of the key file {source} is too short")
    return PlayerKey(parts[0], secret)


def new_server_key(path: str | Path) -> bytes:
    """A new collector key pair in a file that only its owner can read. Gives the public key.
    A file that exists is an error, because a new key stops each game that has the old one."""
    target = Path(path)
    if target.exists():
        raise KeyStoreError(f"{target} exists; the collector has a key already")
    target.parent.mkdir(parents=True, exist_ok=True)
    private = new_private_key()
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(f"{SERVER_TAG} {private.hex()}\n")
    return public_of(private)


def read_server_key(path: str | Path) -> bytes:
    """The private key of the collector."""
    source = Path(path)
    try:
        parts = source.read_text(encoding="ascii").split()
    except (OSError, UnicodeDecodeError) as exc:
        raise KeyStoreError(f"cannot read the collector key {source}: {exc}") from exc
    if len(parts) != 2 or parts[0] != SERVER_TAG:
        raise KeyStoreError(f"{source} is not one line '{SERVER_TAG} <hex>'")
    try:
        private = bytes.fromhex(parts[1])
    except ValueError as exc:
        raise KeyStoreError(f"the collector key {source} is not hex") from exc
    if len(private) != 32:
        raise KeyStoreError(f"the collector key {source} is not 32 bytes")
    return private


def parse_public_key(text: str) -> bytes:
    """A collector public key from its 64 hex digits."""
    try:
        public = bytes.fromhex(text.strip())
    except ValueError as exc:
        raise KeyStoreError("the collector public key is not hex") from exc
    if len(public) != 32:
        raise KeyStoreError("the collector public key is not 32 bytes (64 hex digits)")
    return public
