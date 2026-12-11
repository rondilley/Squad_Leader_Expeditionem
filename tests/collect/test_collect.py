"""The collection of played games on the side of the game and of the workstation (`slcollect`):
the player key file, the wire of protocol 3, the uploader, the settings, and the replay check
of the collected games (`verify`).

The collector itself is the C program of `collector/`; test_c_collector.py tests it on an
OpenBSD host with the real uploader. Each game is a real host game with a save file.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from slcollect import keys as keystore
from slcollect import settings as player_settings
from slcollect import wire
from slcollect.client import send_pending
from slcollect.verify import GameRejected, Verifier, scenario_names, verify_directory
from slhost.savegame import load


def test_a_key_file_reads_back_and_a_bad_line_is_refused(tmp_path):
    key = keystore.PlayerKey("ann", b"s" * 32)
    path = keystore.write_player_file(tmp_path / "collect.key.txt", key)
    assert keystore.read_player_file(path) == key
    assert keystore.parse_key_line(f"p-abcdefghjk {'ab' * 32}").name == "p-abcdefghjk"
    for bad in ("Bad Name " + "ab" * 32, "ann zz", "ann " + "ab" * 8 + "a", "ann", "ann ab" + " x"):
        with pytest.raises(keystore.KeyStoreError):
            keystore.parse_key_line(bad)


def test_the_mac_covers_each_byte_of_the_body():
    secret = b"k" * 32
    auth = wire.auth_line("ann", secret, b'{"a":1}', now=1000)
    assert wire.mac_of(secret, "ann", auth["time"], auth["nonce"], b'{"a":1}') == auth["mac"]
    assert wire.mac_of(secret, "ann", auth["time"], auth["nonce"], b'{"a":2}') != auth["mac"]
    assert wire.mac_of(secret, "bob", auth["time"], auth["nonce"], b'{"a":1}') != auth["mac"], "the MAC covers the key name"
    with pytest.raises(wire.WireError):
        wire.decode_upload(b'{"package": "1", "game": []}')


def test_only_the_collector_private_key_opens_a_request():
    private = wire.new_private_key()
    public = wire.public_of(private)
    plaintext = wire.encode_request("ann", b"k" * 32, b'{"package":"1","game":[{}]}')
    sealed, session = wire.seal_request(public, plaintext)
    assert b"ann" not in sealed and b"package" not in sealed, "nothing goes on the wire in clear text"
    opened, server_session = wire.open_request(private, sealed)
    assert opened == plaintext and server_session == session
    auth, body = wire.decode_request(opened)
    assert auth["key"] == "ann" and body == b'{"package":"1","game":[{}]}'
    assert wire.open_answer(session, wire.seal_answer(server_session, {"stored": True})) == {"stored": True}
    other = wire.new_private_key()
    with pytest.raises(wire.WireError):
        wire.open_request(other, sealed)
    changed = bytearray(sealed)
    changed[-1] ^= 1
    with pytest.raises(wire.WireError):
        wire.open_request(private, bytes(changed))


def test_the_replay_verifies_a_game_and_finds_a_changed_hash(played):
    verifier = Verifier(scenario_names())
    header, lines = load(played)
    good = verifier.check([header, *lines])
    assert good.verified and good.commands == len(lines) and good.human_commands > 0
    changed = [dict(line) for line in lines]
    changed[10]["hash"] = "0" * len(changed[10]["hash"])
    bad = verifier.check([header, *changed])
    assert not bad.verified and "command 10" in bad.reason
    computers = verifier.check([header, *[{**line, "source": "computer"} for line in lines]])
    assert computers.verified and computers.human_commands == 0, "a game of computers only is kept"
    with pytest.raises(GameRejected, match="not a scenario"):
        verifier.check([{**header, "scenario": "no_such_scenario"}, *lines])


def test_the_uploader_keeps_a_game_when_the_collector_does_not_answer(played, tmp_path: Path):
    key = keystore.PlayerKey("player-one", b"k" * 32)
    sent_file = tmp_path / "sent.json"
    public = wire.public_of(wire.new_private_key())
    report = send_pending(played.parent, "127.0.0.1:9", key, public, sent_file, "test", quiet_seconds=0)
    assert report.errors and "did not answer" in report.stopped
    assert json.loads(sent_file.read_text(encoding="utf-8")) == {}, "the game goes again at the next try"


def test_the_settings_keep_the_consent_and_name_the_collector(tmp_path, monkeypatch):
    monkeypatch.setenv("SL_DATA_DIR", str(tmp_path / "player"))
    monkeypatch.delenv("SL_COLLECTOR", raising=False)
    monkeypatch.delenv("SL_COLLECTOR_KEY", raising=False)
    assert player_settings.collector_public_key().hex() == player_settings.DEFAULT_COLLECTOR_PUBLIC_KEY
    monkeypatch.setenv("SL_COLLECTOR_KEY", "ab" * 32)
    assert player_settings.collector_public_key() == bytes.fromhex("ab" * 32)
    first = player_settings.load_settings()
    assert first.consent is None, "the first start asks"
    first.set_consent(True)
    assert player_settings.load_settings().consent is True
    assert player_settings.collector_url(first) == player_settings.DEFAULT_COLLECTOR
    first.collector = "http://example.invalid:1/"
    assert player_settings.collector_url(first) == "http://example.invalid:1"
    monkeypatch.setenv("SL_COLLECTOR", "http://other.invalid:2")
    assert player_settings.collector_url(first) == "http://other.invalid:2"
    assert player_settings.key_file() is None
    keystore.write_player_file(player_settings.data_dir() / keystore.PLAYER_FILE, keystore.PlayerKey("ann", b"s" * 32))
    assert player_settings.key_file() == player_settings.data_dir() / keystore.PLAYER_FILE


def test_the_header_names_no_board_file_and_has_limits(played):
    """A header from the network cannot open a file, and its seed and switches have limits."""
    verifier = Verifier(scenario_names())
    header, lines = load(played)
    traversal = verifier.check([{**header, "board": "../../../../etc/passwd"}, *lines])
    assert traversal.verified, "the board field is not read; the board of the scenario is used"
    other_board = verifier.check([{**header, "board_name": "not-this-board"}, *lines])
    assert not other_board.verified and "board" in other_board.reason
    for bad in ({"seed": float("inf")}, {"seed": 2**64}, {"seed": -1}, {"seed": True}, {"switches": ["a"]}, {"switches": {"k": "v" * 65}}):
        with pytest.raises(GameRejected):
            verifier.check([{**header, **bad}, *lines])
    with pytest.raises(GameRejected, match="no command"):
        verifier.check([header])


def test_a_body_that_breaks_the_parser_is_a_wire_error():
    for body in (
        b'{"game":' + b"[" * 100_000 + b"]" * 100_000 + b',"package":"1"}',
        b'{"game":[{"a":' + b"9" * 5000 + b'}],"package":"1"}',
        b'{"game":[{"a":NaN}],"package":"1"}',
        b'{"game":[{"a":1}],"package":"1"}\xff',
    ):
        with pytest.raises(wire.WireError):
            wire.decode_upload(body)
    assert wire.looks_like_upload(wire.encode_upload([{"a": 1}], "1"))
    assert not wire.looks_like_upload(b'{"package":"1","game":[{}]}')


def test_each_part_of_a_game_has_bounds(played):
    """Bounds on the packet, the header, and each line (owner, 2026-11-28)."""
    header, lines = load(played)
    good = lines[0]
    wire.decode_upload(wire.encode_upload([header, *lines], "t"))
    bad_lines = [
        {**good, "extra": 1},
        {k: v for k, v in good.items() if k != "hash"},
        {**good, "hash": "z" * 64},
        {**good, "hash": good["hash"][:16]},
        {**good, "command_id": "x"},
        {**good, "source": "Human!"},
        {**good, "player": 7},
        {**good, "player": True},
        {**good, "payload": {"action": "x" * 201}},
        {**good, "payload": {"units": list(range(65))}},
        {**good, "payload": {"units": [[1]]}},
        {**good, "payload": {f"k{i}": 1 for i in range(17)}},
        {**good, "payload": {"Bad Name": 1}},
        {**good, "payload": {"n": 10**10}},
    ]
    for line in bad_lines:
        with pytest.raises(wire.WireError):
            wire.decode_upload(wire.encode_upload([header, line], "t"))
    for bad_header in ({**header, "agents": {"a": {"deep": 1}}}, {**header, "Bad Field": 1}, {**header, **{f"f{i}": 1 for i in range(30)}}):
        with pytest.raises(wire.WireError):
            wire.decode_upload(wire.encode_upload([bad_header, good], "t"))
    with pytest.raises(wire.WireError):
        wire.decode_request(b'{"key":"' + b"a" * 600 + b'"}\n{}')


def test_the_collector_address_forms():
    assert wire.parse_address("tars.uberadmin.com:5170") == ("tars.uberadmin.com", 5170)
    assert wire.parse_address("http://172.20.1.175:5170/") == ("172.20.1.175", 5170), "an older settings file"
    assert wire.parse_address("collect.example.org") == ("collect.example.org", 5170)
    assert wire.parse_address("[::1]:6000") == ("::1", 6000)
    for bad in ("", ":5170", "host:0", "host:99999", "host:x"):
        with pytest.raises(wire.WireError):
            wire.parse_address(bad)


def test_the_workstation_sorts_the_collected_games_by_their_replay(played, tmp_path):
    """The collector keeps each game in incoming/; the replay of the workstation sorts them."""
    header, lines = load(played)
    data = tmp_path / "collected"
    incoming = data / "incoming"
    incoming.mkdir(parents=True)
    good = played.read_text(encoding="utf-8")
    (incoming / played.name).write_text(good, encoding="utf-8")
    changed = [dict(line) for line in lines]
    changed[5]["hash"] = "0" * 64
    (incoming / "changed.jsonl").write_text("".join(json.dumps(x, sort_keys=True, separators=(",", ":")) + "\n" for x in [{**header, "game_id": "changed"}, *changed]), encoding="utf-8")
    (incoming / "other.jsonl").write_text(json.dumps({**header, "game_id": "other", "scenario": "no_such_scenario"}) + "\n", encoding="utf-8")
    counts = verify_directory(data, log=lambda _line: None)
    assert counts == {"verified": 1, "unverified": 1, "refused": 1, "same": 0}
    assert (data / "games" / played.name).read_text(encoding="utf-8") == good
    assert (data / "unverified" / "changed.jsonl").exists() and (data / "refused" / "other.jsonl").exists()
    rows = [json.loads(line) for line in (data / "verified.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["folder"] for r in rows} == {"games", "unverified", "refused"}
    assert verify_directory(data, log=lambda _line: None)["same"] == 3, "a game that did not change is not played again"
