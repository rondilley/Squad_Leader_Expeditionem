"""The collection of played games (`slcollect`): the keys, the wire, the replay check, the
collector on a local port, and the uploader of the packaged game.

Each game is a real host game with a save file. The person's commands are the commands of a
scripted agent applied with the source `human`, which is what the host records for a click.
"""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from slagents.base import decide
from slagents.registry import build_engine, make_agent
from slcollect import keys as keystore
from slcollect import settings as player_settings
from slcollect import wire
from slcollect.client import post, send_pending
from slcollect.server import make_server, scenario_names
from slcollect.verify import GameRejected, Verifier
from slhost.savegame import load
from slhost.server import SOURCE_HUMAN, Host

SCENARIO = "s01_guards_counterattack"


def _play(save_dir: Path, commands: int, human_player: int | None = 0, seed: int = 3) -> Path:
    """A host game of `commands` commands; the commands of `human_player` have the source human."""
    engine = build_engine(SCENARIO)
    host = Host(engine, seed=seed, save_dir=save_dir)
    game = host.game
    agents = (make_agent("v1", engine, seed, 0), make_agent("v1", engine, seed, 1))
    for _ in range(commands):
        if game.state.game_over:
            break
        frame = engine.legal_commands(game.state)
        source = SOURCE_HUMAN if frame.player == human_player else "computer"
        game.apply(frame.frame_id, decide(agents[frame.player], game.state, frame), source)
    return game.save.path


def _go_on(path: Path, commands: int, seed: int = 3) -> None:
    """More commands in the same save file, as a resumed game gives."""
    engine = build_engine(SCENARIO)
    host = Host(engine, seed=seed)
    host.resume_from(path)
    game = host.game
    agents = (make_agent("v1", engine, seed, 0), make_agent("v1", engine, seed, 1))
    for _ in range(commands):
        frame = engine.legal_commands(game.state)
        game.apply(frame.frame_id, decide(agents[frame.player], game.state, frame), SOURCE_HUMAN if frame.player == 0 else "computer")


@pytest.fixture(scope="module")
def played(tmp_path_factory) -> Path:
    return _play(tmp_path_factory.mktemp("saves"), 80)


@pytest.fixture()
def collector(tmp_path):
    store = tmp_path / "collect_keys.key.txt"
    key = keystore.add_key(store, "player-one")
    public = keystore.new_server_key(tmp_path / keystore.SERVER_FILE)
    private = keystore.read_server_key(tmp_path / keystore.SERVER_FILE)
    logs: list[str] = []
    server = make_server(tmp_path / "data", store, private, "127.0.0.1", 0, log=logs.append)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"127.0.0.1:{server.server_address[1]}"
    yield url, key, public, store, tmp_path / "data", logs
    server.shutdown()
    server.server_close()


def test_a_key_file_reads_back_and_a_revoked_key_has_no_secret(tmp_path):
    store = tmp_path / "keys.key.txt"
    key = keystore.add_key(store, "ann")
    path = keystore.write_player_file(tmp_path / "collect.key.txt", key)
    assert keystore.read_player_file(path) == key
    assert keystore.active_secret(keystore.load_store(store), "ann") == key.secret
    keystore.revoke_key(store, "ann")
    assert keystore.active_secret(keystore.load_store(store), "ann") is None
    with pytest.raises(keystore.KeyStoreError):
        keystore.add_key(store, "Bad Name")
    with pytest.raises(keystore.KeyStoreError):
        keystore.add_key(store, "ann")


def test_the_mac_covers_each_byte_of_the_body():
    secret = b"k" * 32
    auth = wire.auth_line("ann", secret, b'{"a":1}', now=1000)
    assert wire.mac_of(secret, "ann", auth["time"], auth["nonce"], b'{"a":1}') == auth["mac"]
    assert wire.mac_of(secret, "ann", auth["time"], auth["nonce"], b'{"a":2}') != auth["mac"]
    assert wire.mac_of(secret, "bob", auth["time"], auth["nonce"], b'{"a":1}') != auth["mac"], "the MAC covers the key name"
    with pytest.raises(wire.WireError):
        wire.decode_upload(b'{"package": "1", "game": []}')


def test_only_the_collector_private_key_opens_a_request(tmp_path):
    public = keystore.new_server_key(tmp_path / "server.key.txt")
    private = keystore.read_server_key(tmp_path / "server.key.txt")
    assert wire.public_of(private) == public
    with pytest.raises(keystore.KeyStoreError, match="exists"):
        keystore.new_server_key(tmp_path / "server.key.txt")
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


def test_the_uploader_sends_a_game_once_and_again_when_it_grows(collector, tmp_path):
    url, key, public, _store, data, _logs = collector
    saves = tmp_path / "saves"
    path = _play(saves, 60)
    sent_file = tmp_path / "sent.json"
    first = send_pending(saves, url, key, public, sent_file, "test", quiet_seconds=0)
    assert first.sent == [load(path)[0]["game_id"]] and not first.errors, first.text()
    kept = data / "games" / path.name
    assert kept.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")
    index = [json.loads(line) for line in (data / "index.jsonl").read_text(encoding="utf-8").splitlines()]
    assert index[0]["key"] == "player-one" and index[0]["verified"] is True and "address" not in index[0] and len(index[0]["address_hash"]) == 16
    again = send_pending(saves, url, key, public, sent_file, "test", quiet_seconds=0)
    assert again.sent == [] and again.already == [], "the record of the sent games stops a second send"
    _go_on(path, 20)
    grown = send_pending(saves, url, key, public, sent_file, "test", quiet_seconds=0)
    assert grown.sent == [load(path)[0]["game_id"]], grown.text()
    assert kept.read_text(encoding="utf-8") == path.read_text(encoding="utf-8"), "the collector keeps the longer game"


def test_a_game_of_computers_only_is_sent_and_kept(collector, tmp_path):
    """Each mode goes to the collector, computer against computer too (owner, 2026-11-27)."""
    url, key, public, _store, data, _logs = collector
    saves = tmp_path / "saves"
    path = _play(saves, 30, human_player=None)
    report = send_pending(saves, url, key, public, tmp_path / "sent.json", "test", quiet_seconds=0)
    assert report.sent == [load(path)[0]["game_id"]] and not report.refused, report.text()
    index = [json.loads(line) for line in (data / "index.jsonl").read_text(encoding="utf-8").splitlines()]
    assert index[0]["verified"] is True and index[0]["human_commands"] == 0


def _post_sealed(url: str, sealed: bytes, session: bytes) -> tuple[int, dict]:
    """The status and the answer of one raw packet."""
    answer = wire.open_answer(session, _raw(url, sealed))
    return answer["status"], answer


def test_the_collector_refuses_a_false_key_a_revoked_key_and_a_second_send(collector, played, tmp_path):
    url, key, public, store, _data, _logs = collector
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    false_key = keystore.PlayerKey("player-one", b"x" * 32)
    assert post(url, false_key, public, body)[0] == 401
    unknown = keystore.PlayerKey("nobody", key.secret)
    assert post(url, unknown, public, body)[0] == 401
    plaintext = wire.encode_request(key.name, key.secret, body)
    sealed, session = wire.seal_request(public, plaintext)
    status, answer = _post_sealed(url, sealed, session)
    assert status == 200 and answer["stored"] is True
    status, answer = _post_sealed(url, sealed, session)
    assert status == 401 and "nonce" in answer["error"], "a second send of a seen request"
    stale, stale_session = wire.seal_request(public, wire.encode_request(key.name, key.secret, body, now=1_000_000))
    status, answer = _post_sealed(url, stale, stale_session)
    assert status == 401 and "time" in answer["error"]
    unknown_answer = post(url, unknown, public, body)[1]["error"]
    assert unknown_answer == post(url, false_key, public, body)[1]["error"], "an unknown name and a false MAC look the same"
    keystore.revoke_key(store, "player-one")
    report = send_pending(played.parent, url, key, public, tmp_path / "sent.json", "test", quiet_seconds=0)
    assert "refused the key" in report.stopped


def _raw(url: str, data: bytes) -> bytes:
    """Send raw bytes to the collector and give each byte that comes back."""
    host, port = wire.parse_address(url)
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
        received = b""
        while chunk := sock.recv(4096):
            received += chunk
    return received


def test_the_collector_drops_each_request_that_does_not_open(collector, played, tmp_path):
    """A scanner gets no byte back: no banner, no status, no error page (owner, 2026-11-28)."""
    url, key, public, _store, data, logs = collector
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    good_plaintext = wire.encode_request(key.name, key.secret, body)
    wrong_key = wire.public_of(wire.new_private_key())
    sealed_to_other, _ = wire.seal_request(wrong_key, good_plaintext)
    not_a_game, _ = wire.seal_request(public, wire.encode_request(key.name, key.secret, b"hello"))
    probes = [
        b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET /v1/ping HTTP/1.1\r\nHost: x\r\n\r\n",
        b"OPTIONS * HTTP/1.1\r\n\r\n",
        b"\x16\x03\x01\x00\xa5\x01\x00\x00\xa1\x03\x03" + b"\x00" * 64,
        b"not http at all\r\n\r\n",
        b"POST /v1/games HTTP/1.1\r\nContent-Length: 200\r\n\r\n" + b"A" * 200,
        b"POST /v1/games HTTP/1.1\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body,
        b"POST /v1/games HTTP/1.1\r\nContent-Length: " + str(len(sealed_to_other)).encode() + b"\r\n\r\n" + sealed_to_other,
        b"POST /v1/games HTTP/1.1\r\nContent-Length: " + str(len(not_a_game)).encode() + b"\r\n\r\n" + not_a_game,
        b"POST /admin HTTP/1.1\r\nContent-Length: 4\r\n\r\nabcd",
    ]
    for probe in probes:
        assert _raw(url, probe) == b"", probe[:40]
    assert sum("dropped" in line for line in logs) == len(probes)
    assert not (data / "index.jsonl").exists()
    report = send_pending(played.parent, url, key, wrong_key, tmp_path / "sent.json", "test", quiet_seconds=0)
    assert "public key" in report.stopped, report.text()


def test_the_uploader_keeps_a_game_when_the_collector_does_not_answer(played, tmp_path):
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


# ---------------------------------------------------------------- the security review, 2026-11-28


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


def test_a_game_id_belongs_to_the_first_key_and_has_no_line_break(collector, played, tmp_path):
    url, key, public, store, data, _logs = collector
    header, lines = load(played)
    other = keystore.add_key(store, "player-two")
    newline = wire.encode_upload([{**header, "game_id": "evil\n"}, *lines], "test")
    assert post(url, key, public, newline)[0] == 400
    body = wire.encode_upload([header, *lines], "test")
    assert post(url, key, public, body)[0] == 200
    grown = wire.encode_upload([header, *lines, lines[-1]], "test")
    status, answer = post(url, other, public, grown)
    assert status == 409, "a second key cannot take over the game of the first key"
    assert len(load(data / "games" / played.name)[1]) == len(lines)


def test_a_slow_sender_and_too_many_connections_hold_no_thread(collector, monkeypatch):
    import time

    from slcollect import server as collector_server

    url, _key, _public, _store, _data, _logs = collector
    monkeypatch.setattr(collector_server, "READ_DEADLINE", 1.0)
    host, port = wire.parse_address(url)
    slow = socket.create_connection((host, int(port)), timeout=10)
    slow.sendall(b"POST /v1/games HTTP/1.1\r\nContent-Length: 1000\r\n\r\n")
    start = time.monotonic()
    assert slow.recv(10) == b"" and time.monotonic() - start < 5, "the deadline closes a slow request"
    slow.close()
    held = [socket.create_connection((host, int(port)), timeout=10) for _ in range(collector_server.MAX_PER_ADDRESS)]
    time.sleep(0.2)
    extra = socket.create_connection((host, int(port)), timeout=10)
    start = time.monotonic()
    assert extra.recv(10) == b"" and time.monotonic() - start < 0.9, "a connection past the limit closes at once"
    for sock in [*held, extra]:
        sock.close()


def test_the_drop_log_has_a_limit_and_no_control_character(tmp_path):
    from slcollect.server import DROP_LOG_LIMIT, Collector

    lines: list[str] = []
    collector = Collector(tmp_path / "data", tmp_path / "keys.key.txt", wire.new_private_key(), frozenset(), log=lines.append)
    for _ in range(DROP_LOG_LIMIT + 10):
        collector.log_drop("1.2.3.4", "probe\nfake line", now=100.0)
    collector.log_drop("1.2.3.4", "next minute", now=170.0)
    alerts = [line for line in lines if line.startswith("ALERT")]
    lines = [line for line in lines if not line.startswith("ALERT")]
    assert len(lines) == DROP_LOG_LIMIT + 2 and "10 more drops" in lines[-2]
    assert all("\n" not in line for line in lines) and collector.dropped == DROP_LOG_LIMIT + 11
    assert len(alerts) == 1 and "1.2.3.4 is blocked" in alerts[0], "the guard blocks the address at its points"


def test_key_files_are_private_and_a_broken_store_keeps_the_last_keys(collector, played):
    import os
    import stat

    url, key, public, store, _data, logs = collector
    assert stat.S_IMODE(os.stat(store).st_mode) == 0o600
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    assert post(url, key, public, body)[0] == 200
    store.write_text("{broken", encoding="utf-8")
    os.utime(store, (1, 1))
    grown = wire.encode_upload([header, *lines, lines[-1]], "test")
    assert post(url, key, public, grown)[0] != 401, "the collector keeps the last keys"
    assert any("does not read" in line for line in logs)


def test_the_daily_quota_of_a_key(collector, played, monkeypatch):
    from slcollect import server as collector_server

    url, key, public, _store, _data, _logs = collector
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    monkeypatch.setattr(collector_server, "QUOTA_BYTES", len(body) + 10)
    assert post(url, key, public, body)[0] == 200
    status, answer = post(url, key, public, body)
    assert status == 429 and "one day" in answer["error"]


def test_a_restart_keeps_the_used_nonces_and_the_index_hides_the_address(tmp_path, played):
    from slcollect.server import Collector

    store = tmp_path / "keys.key.txt"
    key = keystore.add_key(store, "ann")
    private = wire.new_private_key()
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    auth = wire.auth_line(key.name, key.secret, body)
    data = tmp_path / "data"
    data.mkdir()
    (data / "index.jsonl").write_text(json.dumps({"game_id": "old", "key": "ann", "address": "10.0.0.1"}) + "\n", encoding="utf-8")
    first = Collector(data, store, private, scenario_names(), log=lambda _: None)
    row = json.loads((data / "index.jsonl").read_text(encoding="utf-8"))
    assert "address" not in row and row["address_hash"] == first.address_hash("10.0.0.1"), "the old index is written again"
    assert first.authenticate(auth, body) == "ann"
    again = Collector(data, store, private, scenario_names(), log=lambda _: None)
    with pytest.raises(PermissionError, match="nonce"):
        again.authenticate(auth, body)


def test_the_daily_quota_of_games_that_are_not_verified(collector, played, monkeypatch):
    from slcollect import server as collector_server

    url, key, public, _store, data, _logs = collector
    header, lines = load(played)
    changed = [dict(line) for line in lines]
    changed[5]["hash"] = "0" * len(changed[5]["hash"])
    first = wire.encode_upload([{**header, "game_id": "bad-1"}, *changed], "test")
    second = wire.encode_upload([{**header, "game_id": "bad-2"}, *changed], "test")
    monkeypatch.setattr(collector_server, "UNVERIFIED_QUOTA_BYTES", len(first) + 10)
    assert post(url, key, public, first)[0] == 200
    status, answer = post(url, key, public, second)
    assert status == 429 and "not verified" in answer["error"]
    assert not (data / "unverified" / "bad-2.jsonl").exists()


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


def test_a_packet_past_the_limit_is_dropped(collector, monkeypatch):
    url, _key, _public, _store, _data, logs = collector
    monkeypatch.setattr(wire, "MAX_PACKET", 1000)
    assert _raw(url, b"\x00" * 2000) == b""
    assert _raw(url, b"\x00" * 10) == b"", "shorter than the seal"
    assert sum("dropped" in line for line in logs) == 2


def test_the_collector_address_forms():
    assert wire.parse_address("tars.uberadmin.com:5170") == ("tars.uberadmin.com", 5170)
    assert wire.parse_address("http://172.20.1.175:5170/") == ("172.20.1.175", 5170), "an older settings file"
    assert wire.parse_address("collect.example.org") == ("collect.example.org", 5170)
    assert wire.parse_address("[::1]:6000") == ("::1", 6000)
    for bad in ("", ":5170", "host:0", "host:99999", "host:x"):
        with pytest.raises(wire.WireError):
            wire.parse_address(bad)


def test_a_packet_refused_for_an_upload_in_progress_uses_no_budget(tmp_path):
    from slcollect.server import Collector

    store = tmp_path / "keys.key.txt"
    key = keystore.add_key(store, "ann")
    collector = Collector(tmp_path / "data", store, wire.new_private_key(), frozenset(), log=lambda _: None)
    body = b'{"game":[{"a":1}],"package":"1"}'
    assert collector.authenticate(wire.auth_line(key.name, key.secret, body), body) == "ann"
    with pytest.raises(OverflowError, match="in progress"):
        collector.authenticate(wire.auth_line(key.name, key.secret, body), body)
    assert len(collector._rates["ann"]) == 1, "the refused packet is not counted"
    collector._busy.pop("ann")  # the end of the first upload
    assert collector.authenticate(wire.auth_line(key.name, key.secret, body), body) == "ann"


def test_a_test_key_can_have_other_limits(tmp_path):
    from slcollect.server import RATE_LIMIT, Collector

    store = tmp_path / "keys.key.txt"
    key = keystore.add_key(store, "load")
    keystore.add_key(store, "player")
    keystore.set_limits(store, "load", {"rate": 500, "concurrent": 3})
    with pytest.raises(keystore.KeyStoreError):
        keystore.set_limits(store, "load", {"rate": 0})
    collector = Collector(tmp_path / "data", store, wire.new_private_key(), frozenset(), log=lambda _: None)
    body = b'{"game":[{"a":1}],"package":"1"}'
    for _ in range(3):
        assert collector.authenticate(wire.auth_line(key.name, key.secret, body), body) == "load"
    with pytest.raises(OverflowError, match="in progress"):
        collector.authenticate(wire.auth_line(key.name, key.secret, body), body)
    assert collector.limits("load")[:2] == (500, 3)
    assert collector.limits("player")[:2] == (RATE_LIMIT, 1), "another key keeps the defaults"
    keystore.set_limits(store, "load", {})
    assert keystore.key_limits(keystore.load_store(store), "load") == {}


def test_an_exempt_address_has_no_limit_of_connections(tmp_path, monkeypatch):
    import time

    from slcollect import server as collector_server

    store = tmp_path / "keys.key.txt"
    keystore.add_key(store, "x")
    server = make_server(tmp_path / "data", store, wire.new_private_key(), "127.0.0.1", 0, log=lambda _: None, exempt=frozenset({"127.0.0.1"}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        held = [socket.create_connection(("127.0.0.1", port), timeout=10) for _ in range(collector_server.MAX_PER_ADDRESS + 3)]
        time.sleep(0.3)
        extra = socket.create_connection(("127.0.0.1", port), timeout=1)
        with pytest.raises(TimeoutError):
            extra.recv(10)  # held open: the exempt address has no limit of 4
        for sock in [*held, extra]:
            sock.close()
    finally:
        server.shutdown()
        server.server_close()
