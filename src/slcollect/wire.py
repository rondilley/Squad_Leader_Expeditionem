"""The upload between the packaged game and the collector (protocol 3, 2026-11-28).

The wire is plain TCP with no HTTP and no control message (owner, 2026-11-28 and
2026-12-09). The collector sends no banner. One connection carries one upload:

    1. The game connects and sends one sealed packet, then closes its side (a half close).
    2. The collector reads to the end, opens the packet, checks it, and keeps the game.
    3. The collector sends one sealed answer and closes the connection.

The collector answers only an upload that it accepts: the packet opens with its key, the body
is in the exact form of the game client, the player key is valid, and the key is in its
limits. For each other packet it closes the connection with no byte.

The collector has an X25519 key pair. The private key stays on the collector
(`collector_server.key.txt`), and each game has the public key (`settings.collector_public_key`):

    packet: <ephemeral public key, 32 bytes> <nonce, 12 bytes> <ChaCha20-Poly1305 ciphertext>
    answer: <nonce, 12 bytes> <ChaCha20-Poly1305 ciphertext of {"accepted": true, "game_id": ..., "stored": ...}>

The AEAD key is HKDF-SHA256 of the X25519 secret of the ephemeral key and the collector key,
with the two public keys in the HKDF info. The plaintext is one JSON line of the player
authentication, a newline, and the upload body:

    {"key": <name>, "time": <seconds since 1970>, "nonce": <32 hex digits>, "mac": <HMAC>}
    {"game": [<header>, <command line>, ...], "package": <version>}

The MAC is HMAC-SHA256 with the player key of "squad-leader-collector/3\n<name>\n<time>\n<nonce>\n
<SHA-256 of the body>". The public key is in each copy of the game, so the seal alone does not
show who sent a packet. The player key does. The time and the nonce stop a second send of a
packet that was seen. "stored" is false when the collector has the game already.

The game lines are the lines of the save file (`slhost.savegame`), the header first.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PROTOCOL = 3
DEFAULT_PORT = 5170
# The largest body that the collector reads. A game of 836 commands is 139 kB, so 4 MB is
# more than 20,000 commands.
MAX_BODY = 4 * 1024 * 1024
# The largest count of command lines in one game.
MAX_LINES = 20_000
SKEW_SECONDS = 600
KEY_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_.")
MAX_KEY_NAME = 64
PUBLIC_KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
SEAL_OVERHEAD = PUBLIC_KEY_BYTES + NONCE_BYTES + TAG_BYTES
_INFO = b"squad-leader-collector/3"
_MAC_LABEL = "squad-leader-collector/3"
# The largest auth line, and the largest packet that the collector reads.
MAX_AUTH = 512
MAX_PACKET = MAX_BODY + MAX_AUTH + SEAL_OVERHEAD
# The largest answer that the game reads.
MAX_ANSWER = 64 * 1024
_AAD_REQUEST = b"request"
_AAD_ANSWER = b"answer"


class WireError(ValueError):
    """A request or an answer that does not agree with the protocol."""


def parse_address(address: str) -> tuple[str, int]:
    """The host and the port of a collector address: `host:port`, `host` (port 5170), or an older
    `http://host:port/` form from a settings file or a package of an older version."""
    text = address.strip()
    for prefix in ("http://", "https://", "tcp://"):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :]
    text = text.split("/", 1)[0]
    if text.startswith("["):  # [IPv6]:port
        host, _, rest = text[1:].partition("]")
        port_text = rest.removeprefix(":")
    elif text.count(":") == 1:
        host, port_text = text.split(":")
    else:
        host, port_text = text, ""
    if not host:
        raise WireError(f"the collector address {address!r} has no host")
    try:
        port = int(port_text) if port_text else DEFAULT_PORT
    except ValueError as exc:
        raise WireError(f"the collector address {address!r} has no valid port") from exc
    if not 0 < port < 65536:
        raise WireError(f"the collector address {address!r} has no valid port")
    return host, port


def valid_key_name(name: Any) -> bool:
    return isinstance(name, str) and 0 < len(name) <= MAX_KEY_NAME and set(name) <= KEY_NAME_CHARS


def body_hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def message(name: str, stamp: str, nonce: str, body: bytes) -> bytes:
    return "\n".join((_MAC_LABEL, name, stamp, nonce, body_hash(body))).encode("ascii")


def mac_of(secret: bytes, name: str, stamp: str, nonce: str, body: bytes) -> str:
    return hmac.new(secret, message(name, stamp, nonce, body), hashlib.sha256).hexdigest()


def auth_line(name: str, secret: bytes, body: bytes, now: float | None = None) -> dict[str, str]:
    """The player authentication of an upload of `body` with this key."""
    stamp = str(int(time.time() if now is None else now))
    nonce = secrets.token_hex(16)
    return {"key": name, "time": stamp, "nonce": nonce, "mac": mac_of(secret, name, stamp, nonce, body)}


def encode_upload(lines: list[dict[str, Any]], package: str) -> bytes:
    return json.dumps({"package": package, "game": lines}, sort_keys=True, separators=(",", ":")).encode("utf-8")


# The bounds of each part of a game (owner, 2026-11-28). The values are a few times the largest
# part of 164 real save files (a header of 279 bytes, a command line of 242 bytes, 3 levels).
HEADER_FIELDS = 24
LINE_FIELDS = frozenset({"command_id", "hash", "payload", "player", "source"})
PAYLOAD_FIELDS = 16
FIELD_NAME = re.compile(r"[a-z_][a-z0-9_]{0,31}")
SHORT_TEXT = 200
LIST_ITEMS = 64
MAX_INT = 10**9
SOURCE = re.compile(r"[a-z_]{1,32}")
HASH = re.compile(r"[0-9a-f]{64}")
COMMAND_ID = re.compile(r"[0-9a-f]{16}")
PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}")
AUTH_FIELDS = frozenset({"key", "time", "nonce", "mac"})


def _scalar(value: Any) -> bool:
    """A short text, a bounded integer, a boolean, or null."""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, int):
        return -MAX_INT <= value <= MAX_INT
    return isinstance(value, str) and len(value) <= SHORT_TEXT


def _flat(value: Any) -> bool:
    """A scalar, or a short list of scalars."""
    return _scalar(value) or (isinstance(value, list) and len(value) <= LIST_ITEMS and all(_scalar(v) for v in value))


def _small_object(value: Any) -> bool:
    """An object of not more than `PAYLOAD_FIELDS` fields with names of the bounds, each value flat."""
    return (
        isinstance(value, dict)
        and len(value) <= PAYLOAD_FIELDS
        and all(isinstance(k, str) and len(k) <= 64 and _flat(v) for k, v in value.items())
    )


def check_header(header: Any) -> None:
    """The bounds of the header line. Each error is a `WireError`."""
    if not isinstance(header, dict) or len(header) > HEADER_FIELDS:
        raise WireError("the header is not an object of the bounds")
    for name, value in header.items():
        if not isinstance(name, str) or not FIELD_NAME.fullmatch(name):
            raise WireError("a header field has a name out of the bounds")
        if not (_flat(value) or _small_object(value)):
            raise WireError(f"the header field {name} is out of the bounds")


def check_line(line: Any, index: int) -> None:
    """The bounds of one command line. Each error is a `WireError`."""
    if not isinstance(line, dict) or not set(line) <= LINE_FIELDS or "payload" not in line or "hash" not in line:
        raise WireError(f"command line {index} does not have the fields of a command line")
    if not isinstance(line["hash"], str) or not HASH.fullmatch(line["hash"]):
        raise WireError(f"command line {index} has no valid hash")
    if "command_id" in line and not (isinstance(line["command_id"], str) and COMMAND_ID.fullmatch(line["command_id"])):
        raise WireError(f"command line {index} has no valid command_id")
    if "source" in line and not (isinstance(line["source"], str) and SOURCE.fullmatch(line["source"])):
        raise WireError(f"command line {index} has no valid source")
    if "player" in line and not (isinstance(line["player"], int) and not isinstance(line["player"], bool) and 0 <= line["player"] <= 1):
        raise WireError(f"command line {index} has no valid player")
    payload = line["payload"]
    if not _small_object(payload) or not all(FIELD_NAME.fullmatch(k) for k in payload):
        raise WireError(f"command line {index} has a payload out of the bounds")


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def decode_upload(body: bytes) -> tuple[str, list[dict[str, Any]]]:
    """The package version and the game lines of an upload body. Each error is a `WireError`."""
    try:
        data = json.loads(body.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:  # bad UTF-8, bad JSON, a deep nest, a long integer
        raise WireError(f"the body is not JSON: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise WireError("the body is not an object")
    package = data.get("package")
    game = data.get("game")
    if set(data) != {"game", "package"}:
        raise WireError("the body has fields that are not game and package")
    if not isinstance(package, str) or not PACKAGE.fullmatch(package):
        raise WireError("the body has no valid package version")
    if not isinstance(game, list) or not game:
        raise WireError("the body has no game lines")
    if len(game) > MAX_LINES + 1:
        raise WireError(f"the game has more than {MAX_LINES} command lines")
    check_header(game[0])
    for index, line in enumerate(game[1:], start=1):
        check_line(line, index)
    # The client writes each body with `encode_upload`. A body in another form (a key two times,
    # spaces, another order, an escape that the client does not write) comes from another
    # program. The check also stops a difference between the parser and the file that is kept.
    if encode_upload(game, package) != body:
        raise WireError("the body is not in the form of the game client")
    return package, game


# ------------------------------------------------------------------ the seal


def new_private_key() -> bytes:
    return X25519PrivateKey.generate().private_bytes_raw()


def public_of(private: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(private).public_key().public_bytes_raw()


def _session_key(shared: bytes, ephemeral_public: bytes, server_public: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO + ephemeral_public + server_public).derive(shared)


def seal_request(server_public: bytes, plaintext: bytes) -> tuple[bytes, bytes]:
    """The sealed body of a request, and the session key that opens its answer."""
    if len(server_public) != PUBLIC_KEY_BYTES:
        raise WireError("the collector public key is not 32 bytes")
    ephemeral = X25519PrivateKey.generate()
    ephemeral_public = ephemeral.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(server_public))
    key = _session_key(shared, ephemeral_public, server_public)
    nonce = os.urandom(NONCE_BYTES)
    return ephemeral_public + nonce + ChaCha20Poly1305(key).encrypt(nonce, plaintext, _AAD_REQUEST), key


def open_request(server_private: bytes, sealed: bytes) -> tuple[bytes, bytes]:
    """The plaintext of a sealed request, and the session key of its answer, or a `WireError`."""
    if len(sealed) <= SEAL_OVERHEAD:
        raise WireError("the body is too short to be sealed")
    ephemeral_public = sealed[:PUBLIC_KEY_BYTES]
    nonce = sealed[PUBLIC_KEY_BYTES : PUBLIC_KEY_BYTES + NONCE_BYTES]
    private = X25519PrivateKey.from_private_bytes(server_private)
    server_public = private.public_key().public_bytes_raw()
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral_public))
    except ValueError as exc:  # a low-order point gives a secret of zeros
        raise WireError("the ephemeral key is not valid") from exc
    key = _session_key(shared, ephemeral_public, server_public)
    try:
        return ChaCha20Poly1305(key).decrypt(nonce, sealed[PUBLIC_KEY_BYTES + NONCE_BYTES :], _AAD_REQUEST), key
    except InvalidTag as exc:
        raise WireError("the body does not open with the collector key") from exc


def seal_answer(key: bytes, data: dict[str, Any]) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    return nonce + ChaCha20Poly1305(key).encrypt(nonce, json.dumps(data, sort_keys=True).encode("utf-8"), _AAD_ANSWER)


def open_answer(key: bytes, sealed: bytes) -> dict[str, Any]:
    try:
        plain = ChaCha20Poly1305(key).decrypt(sealed[:NONCE_BYTES], sealed[NONCE_BYTES:], _AAD_ANSWER)
        data = json.loads(plain.decode("utf-8"))
    except (InvalidTag, ValueError) as exc:
        raise WireError("the answer does not open with the session key") from exc
    if not isinstance(data, dict):
        raise WireError("the answer is not an object")
    return data


def encode_request(name: str, secret: bytes, body: bytes, now: float | None = None) -> bytes:
    """The plaintext of a request: the authentication line, a newline, and the body."""
    return json.dumps(auth_line(name, secret, body, now), sort_keys=True).encode("ascii") + b"\n" + body


def looks_like_upload(body: bytes) -> bool:
    """A check of the bytes of an upload body with no parse: `encode_upload` writes the keys in
    order and with no spaces. The collector drops a body that fails it before the player key and
    before the parse, which makes objects of 20 times the size of the body."""
    return body.startswith(b'{"game":[{"') and body.endswith(b'"}') and b'],"package":"' in body


def decode_request(plaintext: bytes) -> tuple[dict[str, str], bytes]:
    """The authentication line and the body of an opened request, or a `WireError`."""
    first, newline, body = plaintext.partition(b"\n")
    if not newline or not body or len(first) > MAX_AUTH:
        raise WireError("the request has no authentication line and body")
    try:
        auth = json.loads(first.decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WireError("the authentication line is not JSON") from exc
    if not isinstance(auth, dict) or set(auth) != AUTH_FIELDS or not all(isinstance(auth[k], str) for k in AUTH_FIELDS):
        raise WireError("the authentication line does not have exactly a key, a time, a nonce, and a mac")
    return auth, body
