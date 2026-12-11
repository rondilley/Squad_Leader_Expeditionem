"""The key of a player on the player's computer.

A player file is one line, `<name> <secret in hex>`, as `collect.key.txt` next to the game or
in the player's data directory. The player gets the line by mail from the key issuer of the
website and pastes it into the launcher, or the owner makes a key on the collector host:

    doas -u _slcollect slcollect key add NAME

The key store, the key pair of the collector, and the issuer are in the C collector
(`collector/`) on the collector host (owner, 2026-12-09: the host has no Python). The public
key of the collector goes into the game (`settings.collector_public_key`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from slcollect.wire import valid_key_name

PLAYER_FILE = "collect.key.txt"


class KeyStoreError(ValueError):
    """A key file that cannot be read, or a key that is not valid."""


@dataclass(frozen=True)
class PlayerKey:
    name: str
    secret: bytes


def _write_private(path: Path, text: str) -> None:
    """Write a file that only its owner can read (mode 600 on Linux)."""
    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)


def write_player_file(path: str | Path, key: PlayerKey) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_private(target, f"{key.name} {key.secret.hex()}\n")
    return target


def parse_key_line(line: str, where: str = "the key") -> PlayerKey:
    """A player key from its line, `<name> <secret in hex>` (the player file, or the line of
    the key mail that the player pastes into the launcher)."""
    parts = line.split()
    if len(parts) != 2 or not valid_key_name(parts[0]):
        raise KeyStoreError(f"{where} is not one line '<name> <secret>'")
    try:
        secret = bytes.fromhex(parts[1])
    except ValueError as exc:
        raise KeyStoreError(f"the secret of {where} is not hex") from exc
    if len(secret) < 16:
        raise KeyStoreError(f"the secret of {where} is too short")
    return PlayerKey(parts[0], secret)


def read_player_file(path: str | Path) -> PlayerKey:
    source = Path(path)
    try:
        first = source.read_text(encoding="ascii").strip().splitlines()[0]
    except (OSError, IndexError, UnicodeDecodeError) as exc:
        raise KeyStoreError(f"cannot read the key file {source}: {exc}") from exc
    return parse_key_line(first, f"the key file {source}")


def parse_public_key(text: str) -> bytes:
    """A collector public key from its 64 hex digits."""
    try:
        public = bytes.fromhex(text.strip())
    except ValueError as exc:
        raise KeyStoreError("the collector public key is not hex") from exc
    if len(public) != 32:
        raise KeyStoreError("the collector public key is not 32 bytes (64 hex digits)")
    return public
