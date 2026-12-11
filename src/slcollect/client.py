"""The uploader of the packaged game: it sends each saved game at the end of the game.

`send_pending` reads the save directory, and for each game that the collector does not have
in full, it sends the file. Each mode goes: person against person, person against computer,
and computer against computer (owner, 2026-11-27). `sent.json` in the data directory
holds the count of lines that the collector has of each game, so a game that the player
resumed goes again with its new lines. A network error leaves the game for the next try:
the launcher tries at its start and after each game.

Each request is sealed to the public key of the collector (`wire`, protocol 3). The collector
answers only an upload that it accepts (owner, 2026-12-09), with one sealed answer
`{"accepted": true, "game_id": ..., "stored": ...}`. For each other packet it closes the
connection with no byte: a collector key that is not the key of the game, a player key that
is not valid or is revoked, a key over its limits, or a game that it does not take. The
uploader does not know which, so it keeps the game for the next try, and it stops after
`MAX_DROPS` games in a row with no answer.

The uploader never stops the game. Each error is a line of the report.
"""

from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from slcollect import wire
from slcollect.keys import PlayerKey
from slhost.savegame import SaveFileError, load

TIMEOUT_SECONDS = 60.0
# The games in a row with no answer before the uploader stops for this time.
MAX_DROPS = 3
# A save file that changed in the last seconds can be a game in play.
QUIET_SECONDS = 30.0


@dataclass
class UploadReport:
    sent: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    stopped: str = ""

    def text(self) -> str:
        parts = [f"{len(self.sent)} games sent"]
        if self.already:
            parts.append(f"{len(self.already)} the collector had")
        if self.refused:
            parts.append(f"{len(self.refused)} refused")
        if self.errors:
            parts.append(f"{len(self.errors)} to send again later")
        if self.stopped:
            parts.append(f"stopped: {self.stopped}")
        return ", ".join(parts)


def _read_sent(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_sent(path: Path, sent: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(sent, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


class Dropped(ConnectionError):
    """The collector closed the connection with no answer: it did not accept the upload."""


def post(url: str, key: PlayerKey, server_public: bytes, body: bytes, timeout: float = TIMEOUT_SECONDS) -> dict[str, Any]:
    """Send one sealed packet and read the sealed answer of an accepted upload. A network error
    is an `OSError`, a close with no answer is `Dropped`, and an answer that does not open is a
    `wire.WireError`."""
    host, port = wire.parse_address(url)
    packet, session = wire.seal_request(server_public, wire.encode_request(key.name, key.secret, body))
    with socket.create_connection((host, port), timeout=timeout) as connection:
        connection.sendall(packet)
        connection.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        total = 0
        while chunk := connection.recv(65536):
            total += len(chunk)
            if total > wire.MAX_ANSWER:
                raise wire.WireError("the answer of the collector is too long")
            chunks.append(chunk)
    text = b"".join(chunks)
    if not text:
        raise Dropped("the collector closed the connection with no answer")
    answer = wire.open_answer(session, text)
    if answer.get("accepted") is not True:
        raise wire.WireError("the answer of the collector is not an acceptance")
    return answer


def send_pending(
    save_dir: Path,
    url: str,
    key: PlayerKey,
    server_public: bytes,
    sent_file: Path,
    package: str,
    quiet_seconds: float = QUIET_SECONDS,
    now: float | None = None,
) -> UploadReport:
    """Send each game of `save_dir` that the collector does not have in full."""
    report = UploadReport()
    now = time.time() if now is None else now
    sent = _read_sent(sent_file)
    drops = 0
    for path in sorted(Path(save_dir).glob("*.jsonl")):
        try:
            if now - path.stat().st_mtime < quiet_seconds:
                continue
            header, lines = load(path)
        except (OSError, SaveFileError):
            continue
        game_id = str(header["game_id"])
        record = sent.get(game_id, {})
        if isinstance(record, dict) and record.get("lines") == len(lines):
            continue
        body = wire.encode_upload([header, *lines], package)
        if len(body) > wire.MAX_BODY:
            report.refused.append(f"{game_id}: larger than the collector takes")
            sent[game_id] = {"lines": len(lines), "status": "too large"}
            continue
        try:
            answer = post(url, key, server_public, body)
        except Dropped:
            drops += 1
            report.errors.append(f"{game_id}: the collector did not take the game")
            if drops >= MAX_DROPS:
                report.stopped = (
                    f"the collector at {url} took no game: the player key, or the public key of the collector"
                    " in this game, can be wrong, or the key is over its limits"
                )
                break
            continue
        except wire.WireError as exc:
            report.errors.append(f"{game_id}: {exc}")
            report.stopped = f"the collector address or its answer is not valid: {exc}"
            break
        except OSError as exc:
            report.errors.append(f"{game_id}: {exc}")
            report.stopped = f"the collector at {url} did not answer"
            break
        drops = 0
        (report.sent if answer.get("stored") else report.already).append(game_id)
        sent[game_id] = {"lines": len(lines), "status": "kept"}
    _write_sent(sent_file, sent)
    return report
