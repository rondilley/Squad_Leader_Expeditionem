"""The collector does not trust an upload (owner, 2026-11-28): fuzz tests of each step from the
sealed packet to the replay, and tests of the guard that blocks a sender who probes it.

The fuzz tests use a seeded generator, so a failure comes again with the same input.
"""

from __future__ import annotations

import copy
import json
import random
import socket
import threading
import time
from pathlib import Path

import pytest

from slagents.base import decide
from slagents.registry import build_engine, make_agent
from slcollect import guard as guard_module
from slcollect import keys as keystore
from slcollect import wire
from slcollect.client import Dropped, post
from slcollect.guard import Guard, subject_of
from slcollect.server import GAME_ID, Collector, make_server, scenario_names
from slcollect.verify import Verifier
from slhost.savegame import load
from slhost.server import Host

SCENARIO = "s01_guards_counterattack"
# The statuses that a hostile body can get. A 500 is a defect of the collector.
ALLOWED = {200, 400, 401, 409, 413, 422, 429}
DATA_FILES = {"index.jsonl", "nonces.txt", "security.jsonl", "blocks.json", "games", "unverified"}


@pytest.fixture(scope="module")
def game(tmp_path_factory) -> list[dict]:
    engine = build_engine(SCENARIO)
    folder = tmp_path_factory.mktemp("saves")
    host = Host(engine, seed=11, save_dir=folder)
    agents = (make_agent("v1", engine, 11, 0), make_agent("v1", engine, 11, 1))
    for _ in range(60):
        frame = engine.legal_commands(host.game.state)
        host.game.apply(frame.frame_id, decide(agents[frame.player], host.game.state, frame), "computer")
    header, lines = load(host.game.save.path)
    return [header, *lines]


@pytest.fixture()
def keys(tmp_path):
    store = tmp_path / "keys.key.txt"
    key = keystore.add_key(store, "fuzzer")
    keystore.set_limits(store, "fuzzer", {"rate": 100000, "concurrent": 16, "quota_mb": 4096, "unverified_mb": 4096})
    public = keystore.new_server_key(tmp_path / "server.key.txt")
    private = keystore.read_server_key(tmp_path / "server.key.txt")
    return store, key, public, private


def _collector(tmp_path: Path, keys, logs: list[str] | None = None, exempt: frozenset[str] = frozenset()) -> Collector:
    store, _key, _public, private = keys
    return Collector(tmp_path / "data", store, private, scenario_names(), log=(logs.append if logs is not None else lambda _: None), exempt=exempt)


def _sealed(key, public: bytes, body: bytes) -> tuple[bytes, bytes]:
    return wire.seal_request(public, wire.encode_request(key.name, key.secret, body))


def _check_data(data: Path) -> None:
    """Only the files of the collector, each game with a valid name, and each game in games/
    verified again by a new replay."""
    assert {p.name for p in data.iterdir()} <= DATA_FILES, sorted(p.name for p in data.iterdir())
    verifier = Verifier(scenario_names())
    for folder in ("games", "unverified"):
        for path in (data / folder).iterdir():
            assert path.suffix == ".jsonl" and GAME_ID.fullmatch(path.stem), path.name
            if folder == "games":
                lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                assert verifier.check(lines).verified, f"{path.name} is in games/ but its replay does not agree"


# ------------------------------------------------------------------ the seal


def test_a_changed_byte_of_a_sealed_packet_is_dropped(tmp_path, keys, game):
    _store, key, public, _private = keys
    collector = _collector(tmp_path, keys)
    packet, _ = _sealed(key, public, wire.encode_upload(game, "test"))
    rng = random.Random(1977)
    for case in range(400):
        data = bytearray(packet)
        operation = case % 5
        if operation == 0:
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
        elif operation == 1:
            del data[rng.randrange(len(data)) :]
        elif operation == 2:
            data += bytes(rng.randrange(256) for _ in range(rng.randrange(1, 64)))
        elif operation == 3:
            data[: wire.PUBLIC_KEY_BYTES] = bytes(32) if case % 2 else bytes([1] + [0] * 31)  # low-order points
        else:
            start = rng.randrange(len(data))
            data[start : start + 16] = bytes(rng.randrange(256) for _ in range(16))
        assert collector.process(bytes(data), "203.0.113.5") is None, f"case {case}"
    assert not (tmp_path / "data" / "index.jsonl").exists()


def test_an_authentication_line_with_another_field_is_dropped(tmp_path, keys, game):
    _store, key, public, _private = keys
    collector = _collector(tmp_path, keys)
    body = wire.encode_upload(game, "test")
    auth = wire.auth_line(key.name, key.secret, body)
    for changed in ({**auth, "admin": "1"}, {k: v for k, v in auth.items() if k != "nonce"}, {**auth, "time": 5}):
        packet, _ = wire.seal_request(public, json.dumps(changed).encode("ascii") + b"\n" + body)
        assert collector.process(packet, "203.0.113.6") is None


# ------------------------------------------------------------------ the body, from a real key

TOKENS = [
    b'"', b"\\", b"{", b"}", b"[", b"]", b",", b":", b"null", b"true", b"1e999", b"NaN", b"Infinity", b"-0", b"9" * 5000,
    b"\\u0000", b"\\ud800", b" ", b"\x00", b"\xff\xfe", b'"__proto__"', b"../../", b"[" * 100_000, b"{\"a\":" * 50_000,
    b'"game":[]', b'"package":"x"', "é".encode(), b"\\n", b"0x10", b"01",
]


def _byte_mutations(body: bytes, rng: random.Random, count: int):
    for case in range(count):
        data = bytearray(body)
        operation = case % 6
        if operation == 0:
            data[rng.randrange(len(data))] = rng.randrange(256)
        elif operation == 1:
            start = rng.randrange(len(data))
            del data[start : start + rng.randrange(1, 200)]
        elif operation == 2:
            start = rng.randrange(len(data))
            data[start:start] = data[start : start + rng.randrange(1, 400)]
        elif operation == 3:
            data[rng.randrange(len(data)) : 0] = rng.choice(TOKENS)
        elif operation == 4:
            data = bytearray(bytes(data).replace(b'{"command_id"', b'{"command_id":"0000000000000000","command_id"', 1))
        else:
            data = bytearray(bytes(data).replace(b",", b", ", rng.randrange(1, 5)))
        yield bytes(data)


HOSTILE = [
    None, True, -1, 2**63, 2**64, 10**10, -(10**10), 1.5, "", "x" * 10_000, "../../etc/passwd", "a\nb", "\x00", "CON",
    [1] * 65, [[1]], {"a": {"b": 1}}, {f"k{i}": i for i in range(40)}, "s01_guards_counterattack/../x", ".hidden", "‮",
]


def _structure_mutations(game: list[dict], rng: random.Random, count: int):
    for case in range(count):
        lines = copy.deepcopy(game)
        lines[0]["game_id"] = f"{lines[0]['game_id']}-f{case}"  # each case goes to the replay, not to 409
        operation = case % 9
        if operation == 0:
            lines[0][rng.choice(list(lines[0]))] = rng.choice(HOSTILE)
        elif operation == 1:
            lines[0][rng.choice(["game_id", "scenario", "seed", "switches", "board_name"])] = rng.choice(HOSTILE)
        elif operation == 2:
            line = rng.choice(lines[1:])
            line[rng.choice(["payload", "hash", "command_id", "player", "source"])] = rng.choice(HOSTILE)
        elif operation == 3:
            line = rng.choice(lines[1:])
            line["payload"][rng.choice([*line["payload"], "extra"])] = rng.choice(HOSTILE)
        elif operation == 4:
            rng.choice(lines[1:])["hash"] = "%064x" % rng.getrandbits(256)
        elif operation == 5:
            index = rng.randrange(1, len(lines))
            lines.insert(index, copy.deepcopy(lines[rng.randrange(1, len(lines))]))
        elif operation == 6:
            del lines[rng.randrange(1, len(lines))]
        elif operation == 7:
            rng.choice(lines[1:])["extra"] = 1
        else:
            lines = lines[: rng.randrange(1, len(lines))]
        yield wire.encode_upload(lines, "test")


def test_fuzzed_bodies_from_a_real_key_never_break_the_collector(tmp_path, keys, game):
    """Each body gets a known refusal, or it is kept in the right folder. No 500, no exception,
    no file out of its folder, and no game in games/ that a new replay does not verify."""
    collector = _collector(tmp_path, keys)
    rng = random.Random(20261128)
    body = wire.encode_upload(game, "test")
    seen: dict[int, int] = {}
    cases = [*_byte_mutations(body, rng, 600), *_structure_mutations(game, rng, 270)]
    cases.append(wire.encode_upload([game[0], *[game[1]] * (wire.MAX_LINES + 1)], "test"))
    for index, case in enumerate(cases):
        if not wire.looks_like_upload(case):
            seen[-1] = seen.get(-1, 0) + 1  # `process` drops it before the key
            continue
        status, answer = collector.accept("fuzzer", case, "198.51.100.7")
        assert status in ALLOWED, (index, status, answer, case[:200])
        seen[int(status)] = seen.get(int(status), 0) + 1
    _check_data(tmp_path / "data")
    assert seen.get(400, 0) > 300 and seen.get(422, 0) + seen.get(200, 0) > 100, seen
    assert not any(line.get("event") == "defect" for line in _events(tmp_path / "data"))


def test_a_body_in_another_form_is_refused(tmp_path, keys, game):
    collector = _collector(tmp_path, keys)
    body = wire.encode_upload(game, "test")
    spaced = json.dumps({"package": "test", "game": game}, sort_keys=True).encode()
    duplicate = body.replace(b'{"command_id"', b'{"command_id":"0000000000000000","command_id"', 1)
    escaped = body.replace(b'"package":"test"', b'"package":"t\\u0065st"')
    extra = body[:-1] + b',"zz":1}'
    for case in (spaced, duplicate, escaped, extra):
        status, answer = collector.accept("fuzzer", case, "198.51.100.8")
        assert status == 400, (status, answer)
    assert collector.accept("fuzzer", body, "198.51.100.8")[0] == 200


def test_a_replay_past_its_processor_time_is_refused_with_no_strike(tmp_path, keys, game, monkeypatch):
    from slcollect import verify

    monkeypatch.setattr(verify, "REPLAY_CPU_SECONDS", -1.0)
    collector = _collector(tmp_path, keys)
    status, answer = collector.accept("fuzzer", wire.encode_upload(game, "test"), "198.51.100.9")
    assert status == 422 and "processor time" in answer["error"]
    events = _events(tmp_path / "data")
    assert [e["event"] for e in events] == ["replay-too-costly"]


# ------------------------------------------------------------------ the guard


def _events(data: Path) -> list[dict]:
    path = data / "security.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_a_key_that_sends_what_the_client_cannot_make_is_suspended(tmp_path, keys, game):
    _store, key, public, _private = keys
    logs: list[str] = []
    collector = _collector(tmp_path, keys, logs)
    good = wire.encode_upload(game, "test")
    bad = wire.encode_upload([{**game[0], "game_id": "../x"}, *game[1:]], "test")
    for _ in range(guard_module.KEY_STRIKES):
        packet, session = _sealed(key, public, bad)
        assert wire.open_answer(session, collector.process(packet, "192.0.2.1"))["status"] == 400
    packet, session = _sealed(key, public, good)
    answer = wire.open_answer(session, collector.process(packet, "192.0.2.1"))
    assert answer["status"] == 401 and "suspended" in answer["error"]
    assert sum("ALERT" in line for line in logs) == guard_module.KEY_STRIKES + 1
    restarted = _collector(tmp_path, keys)
    packet, session = _sealed(key, public, good)
    assert wire.open_answer(session, restarted.process(packet, "192.0.2.2"))["status"] == 401, "a restart keeps the suspension"
    kinds = [e["event"] for e in _events(tmp_path / "data")]
    assert kinds.count("bad-game-id") >= guard_module.KEY_STRIKES and "suspend" in kinds


def test_the_blocks_grow_and_end(tmp_path):
    logs: list[str] = []
    guard = Guard(tmp_path, logs.append)
    now = 1_000_000.0
    for _ in range(guard_module.ADDRESS_POINTS):
        guard.address_event("192.0.2.9", "drop", 1, "probe", now=now)
    assert guard.address_blocked("192.0.2.9", now=now + 1)
    assert not guard.address_blocked("192.0.2.9", now=now + guard_module.BLOCK_SECONDS[0] + 1)
    later = now + guard_module.BLOCK_SECONDS[0] + 10
    for _ in range(guard_module.ADDRESS_POINTS):
        guard.address_event("192.0.2.9", "drop", 1, "probe", now=later)
    assert guard.address_blocked("192.0.2.9", now=later + guard_module.BLOCK_SECONDS[0] + 1), "the second block is longer"
    assert not guard.address_blocked("192.0.2.10", now=later)
    assert Guard(tmp_path, logs.append).address_blocked("192.0.2.9", now=later + 5), "a restart keeps the block"


def test_an_ipv6_address_counts_as_its_network():
    assert subject_of("2001:db8:1:2:aaaa::1") == subject_of("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert subject_of("2001:db8:1:3::1") != subject_of("2001:db8:1:2::1")
    assert subject_of("::ffff:192.0.2.7") == "192.0.2.7"
    assert subject_of("not\nan address") == "not\\x0aan address"


def test_the_security_log_has_a_limit_and_no_control_character(tmp_path, monkeypatch):
    monkeypatch.setattr(guard_module, "EVENTS_PER_MINUTE", 5)
    guard = Guard(tmp_path, lambda _: None)
    for _ in range(12):
        guard.event("probe", now=50.0, detail="x\ny" * 200)
    guard.event("probe", now=120.0)
    text = (tmp_path / "security.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    assert len(events) == 7 and events[-2] == {"time": 120.0, "event": "skipped", "count": 7}
    assert all(len(e.get("detail", "")) <= guard_module.MAX_DETAIL for e in events) and "\\x0a" in events[0]["detail"]


def test_the_counts_have_a_limit_of_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(guard_module, "MAX_SUBJECTS", 50)
    monkeypatch.setattr(guard_module, "EVENTS_PER_MINUTE", 0)
    guard = Guard(tmp_path, lambda _: None)
    for i in range(500):
        guard.address_event(f"10.0.{i // 256}.{i % 256}", "drop", 1, now=1000.0)
    assert len(guard._points) <= 50


# ------------------------------------------------------------------ through the network


def _serve(tmp_path: Path, keys, exempt: frozenset[str] = frozenset(), logs: list[str] | None = None):
    store, _key, _public, private = keys
    server = make_server(tmp_path / "data", store, private, "127.0.0.1", 0, log=(logs.append if logs is not None else lambda _: None), exempt=exempt)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"127.0.0.1:{server.server_address[1]}"


def _raw(url: str, data: bytes) -> bytes:
    host, port = wire.parse_address(url)
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
        received = b""
        while chunk := sock.recv(4096):
            received += chunk
    return received


def test_a_probing_address_is_blocked_and_an_exempt_address_is_not(tmp_path, keys, game):
    _store, key, public, _private = keys
    body = wire.encode_upload(game, "test")
    for exempt, blocked in ((frozenset(), True), (frozenset({"127.0.0.1"}), False)):
        folder = tmp_path / ("blocked" if blocked else "exempt")
        server, url = _serve(folder, keys, exempt)
        try:
            for _ in range(guard_module.ADDRESS_POINTS):
                assert _raw(url, b"GET / HTTP/1.1\r\n\r\n") == b""
            if blocked:
                with pytest.raises((Dropped, ConnectionError)):
                    post(url, key, public, body)
            else:
                assert post(url, key, public, body)[0] == 200
        finally:
            server.shutdown()
            server.server_close()


def test_the_bytes_in_memory_have_a_limit(tmp_path, keys, monkeypatch):
    from slcollect import server as collector_server

    monkeypatch.setattr(collector_server, "MAX_BUFFERED_BYTES", 10_000)
    logs: list[str] = []
    server, url = _serve(tmp_path, keys, logs=logs)
    try:
        assert _raw(url, b"x" * 50_000) == b""
        assert any("too slow, too long, or broken" in line for line in logs)
    finally:
        server.shutdown()
        server.server_close()


def test_five_replays_run_at_one_time_in_the_threads_of_the_collector(tmp_path, keys, game):
    """Eight uploads at the same time: five replays run, three wait (owner, 2026-11-28)."""
    from concurrent.futures import ThreadPoolExecutor

    _store, key, public, _private = keys
    server, url = _serve(tmp_path, keys, exempt=frozenset({"127.0.0.1"}))  # eight connections from one address
    verifier = server.collector.replays
    real = verifier.check
    running, peak, threads, lock = [0], [0], set(), threading.Lock()

    def slow_check(lines):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            threads.add(threading.get_ident())
        time.sleep(0.4)
        try:
            return real(lines)
        finally:
            with lock:
                running[0] -= 1

    verifier.check = slow_check
    try:
        bodies = [wire.encode_upload([{**game[0], "game_id": f"{game[0]['game_id']}-{i}"}, *game[1:]], "test") for i in range(8)]
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda b: post(url, key, public, b), bodies))
        assert [s for s, _ in results] == [200] * 8 and all(a["verified"] for _, a in results)
        assert peak[0] == 5 and len(threads) >= 5, (peak, len(threads))
    finally:
        server.shutdown()
        server.server_close()
