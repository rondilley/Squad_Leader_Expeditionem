"""The C collector (`collector/`) on an OpenBSD host, with the real game client.

The tests run when SL_COLLECT_TEST_HOST names an OpenBSD host (see conftest.py). Each game is
a real host game with a save file. The client seals each packet with protocol 3
(`slcollect.wire`), and the collector of C opens it with libcrypto of the base system.

The Python cases (`collector/test/make_cases.py`) compare the check of each upload body and
each log line of the C code with the Python reference, thousands of times.
"""

from __future__ import annotations

import gzip
import json
import os
import secrets
import socket
import sys
import time

import pytest

from slcollect import keys as keystore
from slcollect import wire
from slcollect.client import Dropped, post, send_pending
from slhost.savegame import load

from .conftest import ROOT, go_on, open_tunnel, play_game

sys.path.insert(0, str(ROOT / "collector" / "test"))
import make_cases  # noqa: E402


def _raw(url: str, data: bytes, timeout: float = 20) -> bytes:
    """Send raw bytes to the collector and give each byte that comes back."""
    host, port = wire.parse_address(url)
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
        received = b""
        while chunk := sock.recv(4096):
            received += chunk
    return received


def _refused(collector, key, body, *parts: str) -> None:
    """The collector closes the connection with no byte, and one `result=refused` line of its
    log has each part of the cause."""
    with pytest.raises(Dropped):
        post(collector.url, key, collector.public, body)
    deadline = time.monotonic() + 5
    while not any("result=refused" in line and all(p in line for p in parts) for line in collector.log().splitlines()):
        assert time.monotonic() < deadline, f"no line with {parts!r} in the log: {collector.log()[-2000:]}"
        time.sleep(0.2)


def _index(collector) -> list[dict]:
    return [json.loads(line) for line in collector.read("index.jsonl").splitlines() if line]


def test_the_c_code_agrees_with_the_python_reference_on_each_case(remote, tmp_path):
    cases = tmp_path / "cases.txt"
    sys.argv = ["make_cases", str(cases), "--count", "6000", "--seed", str(int(time.time()))]
    assert make_cases.main() == 0
    remote.run(f"gunzip > {remote.directory}/cases.txt", data=gzip.compress(cases.read_bytes()))
    out = remote.run(f"cd {remote.directory}/collector && ./test_slcollect cases ../cases.txt")
    assert out.strip().endswith(", 0 failures"), out[-3000:]


def test_the_uploader_sends_a_game_once_and_again_when_it_grows(c_collector, tmp_path):
    collector = c_collector()
    key = collector.keys["player-one"]
    saves = tmp_path / "saves"
    path = play_game(saves, 60)
    sent_file = tmp_path / "sent.json"
    first = send_pending(saves, collector.url, key, collector.public, sent_file, "test", quiet_seconds=0)
    game_id = load(path)[0]["game_id"]
    assert first.sent == [game_id] and not first.errors, first.text()
    assert collector.read(f"incoming/{game_id}.jsonl") == path.read_text(encoding="utf-8"), "the collector keeps the lines of the save file"
    index = _index(collector)
    assert index[0]["key"] == "player-one" and index[0]["game_id"] == game_id and "address" not in index[0] and len(index[0]["address_hash"]) == 16
    assert json.loads(sent_file.read_text(encoding="utf-8"))[game_id]["status"] == "kept"
    again = send_pending(saves, collector.url, key, collector.public, sent_file, "test", quiet_seconds=0)
    assert again.sent == [] and again.already == [], "the record of the sent games stops a second send"
    go_on(path, 20)
    grown = send_pending(saves, collector.url, key, collector.public, sent_file, "test", quiet_seconds=0)
    assert grown.sent == [game_id], grown.text()
    assert collector.read(f"incoming/{game_id}.jsonl") == path.read_text(encoding="utf-8"), "the collector keeps the longer game"
    answer = post(collector.url, key, collector.public, wire.encode_upload(list(load(path)[:1]) + load(path)[1], "test"))
    assert answer == {"accepted": True, "game_id": game_id, "stored": False}, "the collector has this game: accepted, not stored"


def test_a_game_of_computers_only_is_sent_and_kept(c_collector, tmp_path):
    collector = c_collector()
    saves = tmp_path / "saves"
    path = play_game(saves, 30, human_player=None)
    report = send_pending(saves, collector.url, collector.keys["player-one"], collector.public, tmp_path / "sent.json", "test", quiet_seconds=0)
    assert report.sent == [load(path)[0]["game_id"]] and not report.refused, report.text()


def test_the_collector_refuses_a_false_key_a_revoked_key_and_a_second_send_with_no_byte(c_collector, played):
    collector = c_collector()
    key = collector.keys["player-one"]
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    for other in (keystore.PlayerKey("player-one", b"x" * 32), keystore.PlayerKey("nobody", key.secret)):
        _refused(collector, other, body, f"key={other.name} ", "the key is not known")
    sealed, session = wire.seal_request(collector.public, wire.encode_request(key.name, key.secret, body))
    first = wire.open_answer(session, _raw(collector.url, sealed))
    assert first == {"accepted": True, "game_id": header["game_id"], "stored": True}
    assert _raw(collector.url, sealed) == b"", "a captured packet does not go again"
    assert "the nonce was used before" in collector.log()
    late = wire.encode_request(key.name, key.secret, body, now=time.time() - 3600)
    sealed, session = wire.seal_request(collector.public, late)
    assert _raw(collector.url, sealed) == b""
    assert "not near the time of the collector" in collector.log()
    collector.slcollect(f"key revoke -k {collector.store} player-one")
    _refused(collector, key, wire.encode_upload([{**header, "game_id": "g-2"}, *lines], "test"), "key=player-one ", "the key is not known, it is revoked")


def test_the_collector_drops_each_request_that_does_not_open(c_collector, played, tmp_path):
    """A scanner gets no byte back: no banner, no status, no error page (owner, 2026-11-28)."""
    collector = c_collector()
    key = collector.keys["player-one"]
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    wrong_key = wire.public_of(wire.new_private_key())
    sealed_to_other, _ = wire.seal_request(wrong_key, wire.encode_request(key.name, key.secret, body))
    not_a_game, _ = wire.seal_request(collector.public, wire.encode_request(key.name, key.secret, b"hello"))
    no_auth, _ = wire.seal_request(collector.public, b'{"key": "x"}' + body)
    probes = [
        b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",
        b"OPTIONS * HTTP/1.1\r\n\r\n",
        b"\x16\x03\x01\x00\xa5\x01\x00\x00\xa1\x03\x03" + b"\x00" * 64,
        b"SSH-2.0-OpenSSH_9.0\r\n",
        b"POST /v1/games HTTP/1.1\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body,
        sealed_to_other,
        not_a_game,
        no_auth,
        b"\x00" * 10,
        b"",
    ]
    before = collector.log().count("result=dropped")  # the check of the tunnel is one empty connection
    for probe in probes:
        assert _raw(collector.url, probe) == b"", probe[:40]
    deadline = time.monotonic() + 5
    while collector.log().count("result=dropped") - before < len(probes) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert collector.log().count("result=dropped") - before == len(probes), collector.log()
    assert collector.read("index.jsonl") == ""
    report = send_pending(played.parent, collector.url, key, wrong_key, tmp_path / "sent.json", "test", quiet_seconds=0)
    assert not report.sent and "did not take the game" in report.errors[0], report.text()
    with pytest.raises(Dropped):
        post(collector.url, key, wrong_key, body)


def test_a_body_that_the_client_cannot_make_is_refused_and_counted(c_collector, played):
    collector = c_collector()
    key = collector.keys["player-one"]
    header, lines = load(played)
    good = wire.encode_upload([header, *lines], "test")
    _refused(collector, key, good.replace(b'","', b'", "', 1), "form of the game client")
    _refused(collector, key, wire.encode_upload([{**header, "game_id": "evil\n"}, *lines], "test"), "no valid game_id")
    _refused(collector, key, wire.encode_upload([header, {**lines[0], "player": 7}], "test"), "has no valid player")
    _refused(collector, key, good, "key=player-one ", "the key is suspended to")
    security = [json.loads(line) for line in collector.read("security.jsonl").splitlines()]
    assert [e["event"] for e in security if e.get("key") == "player-one"].count("bad-body") == 2
    assert any(e["event"] == "suspend" for e in security)


def test_a_game_id_belongs_to_the_first_key(c_collector, played):
    collector = c_collector()
    other = collector.add_key("player-two")
    header, lines = load(played)
    body = wire.encode_upload([header, *lines], "test")
    assert post(collector.url, collector.keys["player-one"], collector.public, body)["stored"] is True
    _refused(collector, other, wire.encode_upload([header, *lines, lines[-1]], "test"), "key=player-two ", "the collector has another game")
    shorter = wire.encode_upload([header, *lines[:-1]], "test")
    with pytest.raises(Dropped):
        post(collector.url, collector.keys["player-one"], collector.public, shorter)
    assert len(collector.read(f"incoming/{header['game_id']}.jsonl").splitlines()) == len(lines) + 1


def test_the_rate_and_the_daily_quota_of_a_key(c_collector, played):
    collector = c_collector()
    key = collector.keys["player-one"]
    collector.slcollect(f"key limits -k {collector.store} -r 2 -q 1 player-one")
    header, lines = load(played)
    for n in range(2):
        assert post(collector.url, key, collector.public, wire.encode_upload([{**header, "game_id": f"r-{n}"}, *lines], "test"))["stored"] is True
    _refused(collector, key, wire.encode_upload([{**header, "game_id": "r-3"}, *lines], "test"), "more than 2 uploads in 60 s")
    collector.slcollect(f"key limits -k {collector.store} -r 100 -q 1 player-one")
    big = b'{"game":[{"x":"' + b"a" * (1024 * 1024) + b'"}],"package":"t"}'
    _refused(collector, key, big, "more than 1 MB in one day")


def test_a_restart_keeps_the_used_nonces(c_collector, played):
    collector = c_collector()
    key = collector.keys["player-one"]
    header, lines = load(played)
    sealed, session = wire.seal_request(collector.public, wire.encode_request(key.name, key.secret, wire.encode_upload([header, *lines], "test")))
    assert wire.open_answer(session, _raw(collector.url, sealed))["accepted"] is True
    collector.stop()
    collector.start()
    assert _raw(collector.url, sealed) == b""
    assert "the nonce was used before" in collector.log()
    assert "stops" in collector.log(), "SIGTERM stops the collector with a log line"


def test_a_slow_sender_and_too_many_connections_are_closed(c_collector):
    collector = c_collector(exempt=False)
    host, port = wire.parse_address(collector.url)
    slow = socket.create_connection((host, int(port)), timeout=30)
    slow.sendall(b"POST /v1/games HTTP/1.1\r\nContent-Length: 1000\r\n\r\n")
    start = time.monotonic()
    assert slow.recv(10) == b"" and 9 < time.monotonic() - start < 16, "a pause of 10 s closes a slow request"
    slow.close()
    held = [socket.create_connection((host, int(port)), timeout=30) for _ in range(4)]
    time.sleep(1.0)
    extra = socket.create_connection((host, int(port)), timeout=30)
    start = time.monotonic()
    assert extra.recv(10) == b"" and time.monotonic() - start < 3, "a connection past the limit of 4 closes at once"
    for sock in [*held, extra]:
        sock.close()
    assert "the connection limit" in collector.log()


def test_the_guard_blocks_an_address_that_sends_bad_packets(c_collector):
    collector = c_collector(exempt=False)
    for _ in range(20):
        assert _raw(collector.url, b"GET / HTTP/1.1\r\n\r\n") == b""
    deadline = time.monotonic() + 10
    while "is blocked" not in collector.log() and time.monotonic() < deadline:
        time.sleep(0.3)
    assert "ALERT the address 127.0.0.1 is blocked for 900 s" in collector.log()
    assert '"event":"block"' in collector.read("security.jsonl")
    blocks = collector.read("blocks.txt")
    assert blocks.startswith("sl-collect-blocks 1\n") and "address 127.0.0.1 " in blocks


def test_the_drop_log_has_a_limit_and_no_control_character(c_collector):
    collector = c_collector()
    for _ in range(25):
        assert _raw(collector.url, b"probe\nfake line\x1b[31m" + b"\x00" * 70) == b""
    log = collector.log()
    assert log.count("result=dropped") == 20, "at most 20 drop lines a minute"
    assert "\x1b" not in log and "fake line" not in log, "a drop line has no byte of the packet"


# ------------------------------------------------------------------ the issuer


def test_the_issuer_service_detaches_from_the_terminal_and_survives_sighup(remote, c_collector):
    """The issuer goes into the background itself: a new session with no terminal, under init,
    so the end of the shell that started it cannot stop it. A start that fails gives exit 1
    and its cause before the detach."""
    collector = c_collector()
    base = f"{collector.base}/detach"
    flags = (
        f"issuer --log {base}/www/keyrequests.log --queue {base}/queue --failed {base}/failed"
        f" --state {base}/state.txt --keys {collector.store} --interval 1"
    )
    remote.run(f"mkdir -p {base}/www && : > {base}/www/keyrequests.log")
    collector.slcollect(flags)
    pid = ""
    try:
        deadline = time.monotonic() + 10
        while not pid and time.monotonic() < deadline:
            pid = remote.run(f"pgrep -u {remote.user} -f '[i]ssuer --log {base}/' || true").strip()
            time.sleep(0.3)
        assert pid.isdigit(), f"the issuer does not run: {pid!r}"
        ppid, tty, session = remote.run(f"ps -o ppid=,tt=,sess= -p {pid}").split()
        assert ppid == "1" and tty == "??" and session == pid, (ppid, tty, session)
        remote.run(f"kill -HUP {pid}; sleep 1; kill -0 {pid}")
    finally:
        # Each issuer of this test, also when the check of the process failed.
        remote.run(f"pkill -u {remote.user} -f '[i]ssuer --log {base}/'", check=False)
    bad = remote.run(f"cd {collector.base} && {remote.directory}/collector/slcollect {flags.replace(base + '/www/', '/nonexistent/')} 2>&1; echo exit=$?")
    assert "exit=1" in bad and "does not exist" in bad, bad


def test_the_issuer_mails_a_key_for_each_request_of_the_httpd_log(remote, c_collector, played):
    collector = c_collector()
    base = collector.base
    www = f"{base}/www"
    email = f"{remote.user}@{remote.hostname}"
    mailbox = f"/var/mail/{remote.user}"
    had_mail = remote.run(f"test -e {mailbox} && echo yes", check=False).strip() == "yes"
    before = remote.run(f"cat {mailbox} 2>/dev/null", check=False) if had_mail else ""

    def line(address: str, query: str) -> str:
        return f'www.slexpeditionem.com {address} - - [09/Dec/2026:12:00:00 +0000] "GET /keyrequest?{query} HTTP/1.1" 303 0\n'

    good = f"email={email.replace('@', '%40')}&player=Tester_1&website=&consent=yes"
    lines = (
        line("203.0.113.7", good)
        + line("203.0.113.8", f"email=x%40example.com&player=bot&website=http%3A%2F%2Fspam&consent=yes")
        + 'www.slexpeditionem.com 203.0.113.9 - - [09/Dec/2026:12:00:01 +0000] "GET /index.html HTTP/1.1" 200 512\n'
        + line("203.0.113.7", good.replace("yes", "no"))
    )
    remote.run(f"mkdir -p {www} && cat > {www}/keyrequests.log", data=lines.encode())
    issuer = (
        f"issuer --once --log {www}/keyrequests.log --queue {base}/queue --failed {base}/failed --state {base}/state.txt"
        f" --keys {collector.store} --from keys@{remote.hostname} --site www.slexpeditionem.com"
    )
    try:
        out = collector.slcollect(issuer)
        assert "sent_new 1, sent_again 0, refused 0" in out, out
        assert "trap field website has text" in out and "no consent" in out
        assert email not in out, "the log of the issuer has no e-mail address"
        listed = collector.slcollect(f"key list -k {collector.store}")
        issued = [row for row in listed.splitlines() if f"email {email}" in row]
        assert len(issued) == 1 and "player tester_1" in issued[0], listed
        name = issued[0].split()[0]
        deadline = time.monotonic() + 30
        while name not in remote.run(f"cat {mailbox} 2>/dev/null", check=False):
            assert time.monotonic() < deadline, "smtpd did not deliver the key mail"
            time.sleep(1)
        mail = remote.run(f"cat {mailbox}")[len(before):]
        key_line = next(row for row in mail.splitlines() if row.startswith(name + " "))
        key = keystore.parse_key_line(key_line)
        assert "Subject: Your Squad Leader Expeditionem player key" in mail and "Auto-Submitted: auto-replied" in mail

        # The key of the mail uploads a game.
        header, game_lines = load(played)
        answer = post(collector.url, key, collector.public, wire.encode_upload([header, *game_lines], "test"))
        assert answer["stored"] is True, answer

        # A second request in 15 minutes is refused; after the log moves, the rest is read.
        remote.run(f"cat >> {www}/keyrequests.log", data=line("203.0.113.7", good).encode())
        remote.run(f"mv {www}/keyrequests.log {www}/keyrequests.log.0 && : > {www}/keyrequests.log")
        out = collector.slcollect(issuer)
        assert "refused 1" in out and "had a mail in the last 900 s" in out, out
        state = remote.run(f"cat {base}/state.txt")
        assert state.startswith("slx-issuer-state 2\n") and email not in state, "the state keeps a keyed hash of each address"
    finally:
        if not had_mail:
            remote.run(f": > {mailbox}", check=False)


def test_the_binary_package_installs_with_no_build_and_refuses_another_release(remote, tmp_path):
    """tools/collect_package.py builds on the host; install_prebuilt of the real install script
    takes the package with no compiler, and refuses another release, another machine, and a
    changed binary."""
    sys.path.insert(0, str(ROOT / "tools"))
    import collect_package

    assert collect_package.main(["--build-host", remote.host, *(["--ssh-key", remote.ssh_key] if remote.ssh_key else []), "--out", str(tmp_path)]) == 0
    (package,) = tmp_path.glob("slcollect-*-openbsd-*.tgz")
    name = collect_package.check_package(package.read_bytes())
    script = (ROOT / "tools" / "collect_service.sh").read_text(encoding="utf-8")
    function = script[script.index("install_prebuilt() {"):]
    function = function[: function.index("\n}\n") + 3]
    work = f"{remote.directory}/package"
    remote.run(f"mkdir -p {work}/target && cd {work} && tar -xzf -", data=package.read_bytes())
    remote.run(f"cat > {work}/fn.sh", data=function.encode())
    # The real install sets the owner root:bin; the test account has no doas, so install(1) is a copy.
    runner = (
        "set -eu\n"
        'die() { echo "ERROR $*" >&2; exit 1; }\n'
        'install() { shift 6; cp "$1" "$2"; }\n'
        f"STAGE={work}/{name}\nPROGRAM={work}/target/slcollect\n"
        f". {work}/fn.sh\ninstall_prebuilt\n"
        f'"$PROGRAM.new" version\n'
        f'"$PROGRAM.new" server-key new {work}/target/server.key.txt\n'
    )
    remote.run(f"cat > {work}/run.sh", data=runner.encode())
    out = remote.run(f"cd {work} && sh run.sh 2>&1")
    version = (ROOT / "collector" / "slcollect.h").read_text(encoding="utf-8").split('SL_VERSION\t\t"', 1)[1].split('"', 1)[0]
    assert "0 failures" in out and f"slcollect {version}" in out, out
    release = remote.run("uname -r").strip()
    assert remote.run(f"stat -f %Lp {work}/target/server.key.txt").strip() == "600"
    info = f"{work}/{name}/BUILD_INFO"
    assert "libcrypto.so" in remote.run(f"cat {info}")

    def again() -> str:
        remote.run(f"rm -f {work}/target/*")
        return remote.run(f"cd {work} && sh run.sh 2>&1; echo exit=$?", check=False)

    remote.run(f"sed -i 's/^release=.*/release=0.0/' {info}")
    out = again()
    assert "exit=1" in out and "the package is for OpenBSD 0.0" in out and f"this host is {release}" in out, out
    remote.run(f"sed -i -e 's/^release=.*/release={release}/' -e 's/^machine=.*/machine=sparc64/' {info}")
    out = again()
    assert "exit=1" in out and "sparc64" in out, out
    machine = remote.run("uname -m").strip()
    remote.run(f"sed -i 's/^machine=.*/machine={machine}/' {info} && chmod u+w {work}/{name}/bin/slcollect && printf x >> {work}/{name}/bin/slcollect")
    remote.run(f"rm -f {work}/target/*")
    out = remote.run(f"cd {work} && sh run.sh 2>&1; echo exit=$?", check=False)
    assert "exit=1" in out and "checksums of the package do not agree" in out, out
    assert remote.run(f"ls {work}/target").strip() == "", "a refused package installs nothing"


# ------------------------------------------------------------------ the protections of the daemon

FUZZ_SECONDS = int(os.environ.get("SL_COLLECT_FUZZ_SECONDS", "20"))
FUZZ_TARGETS = ("body", "auth", "packet", "logline", "email", "keys")


def test_the_executable_has_the_protections_of_a_program_on_the_internet(remote):
    """PIE, a read-only GOT after the start (RELRO with BIND_NOW), no writable code, no text
    relocation, and the stack protector of OpenBSD (__guard_local)."""
    program = f"{remote.directory}/collector/slcollect"
    assert "DYN" in remote.run(f"readelf -hW {program} | grep Type"), "a PIE executable"
    dynamic = remote.run(f"readelf -dW {program}")
    assert "BIND_NOW" in dynamic and "PIE" in dynamic and "TEXTREL" not in dynamic, dynamic
    headers = remote.run(f"readelf -lW {program}")
    assert "GNU_RELRO" in headers, headers
    for row in headers.splitlines():
        parts = row.split()
        if parts and parts[0] == "LOAD":
            flags = " ".join(parts[6:-1])  # Type Offset VirtAddr PhysAddr FileSiz MemSiz Flg Align
            assert not ("W" in flags and "E" in flags), f"a segment that is writable and executable: {row}"
    assert "__guard_local" in remote.run(f"nm {program}"), "the stack protector"


def test_the_collector_starts_only_as_root_or_for_a_test(remote):
    """As a user that is not root, the collector cannot chroot: it stops unless --no-chroot
    says that this is a test. A bad option stops it before it opens a port."""
    program = f"{remote.directory}/collector/slcollect"
    out = remote.run(f"{program} serve --port 1 2>&1; echo exit=$?", check=False)
    assert "exit=1" in out and "start the collector as root" in out, out
    out = remote.run(f"{program} serve --no-chroot --log-limit -5 2>&1; echo exit=$?", check=False)
    assert "exit=1" in out and "--log-limit" in out, out
    out = remote.run(f"{program} serve --no-chroot --syslog-facility mail 2>&1; echo exit=$?", check=False)
    assert "exit=1" in out and "facility mail is not known" in out, out


def test_the_log_has_one_line_for_each_connection_and_the_counts(c_collector, played):
    """Each line comes through syslog(3) (LOG_PERROR gives the same line on stderr) with the
    name and the process ID. An accepted upload gives its connection, key, game, bytes, and
    time. SIGUSR1 gives the counts. No secret and no part of the body goes to the log."""
    collector = c_collector()
    key = collector.keys["player-one"]
    header, lines = load(played)
    assert post(collector.url, key, collector.public, wire.encode_upload([header, *lines], "test"))["stored"] is True
    deadline = time.monotonic() + 5
    while "result=accepted" not in collector.log() and time.monotonic() < deadline:
        time.sleep(0.2)
    accepted = [row for row in collector.log().splitlines() if "result=accepted" in row]
    assert len(accepted) == 1, collector.log()
    row = accepted[0]
    assert row.startswith(f"slcollect[{collector.pid}]: conn="), row
    assert f"key=player-one game={header['game_id']}" in row and 'reason="kept, ' in row, row
    fields = dict(part.split("=", 1) for part in row.split(": ", 1)[1].split(" reason=")[0].split())
    assert int(fields["bytes_in"]) > 100 and int(fields["bytes_out"]) > 20 and int(fields["ms"]) >= 0, fields
    assert fields["src"] == "127.0.0.1" and fields["port"].isdigit(), fields
    collector.remote.run(f"kill -USR1 {collector.pid}")
    deadline = time.monotonic() + 5
    while "stats total" not in collector.log() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert "accepted=1" in [r for r in collector.log().splitlines() if "stats total" in r][0]
    assert key.secret.hex() not in collector.log(), "no secret in the log"


@pytest.fixture(scope="module")
def remote_seeds(remote, tmp_path_factory) -> str:
    """A file of seeds (the cases of make_cases.py) on the host."""
    cases = tmp_path_factory.mktemp("seeds") / "cases.txt"
    sys.argv = ["make_cases", str(cases), "--count", "3000", "--seed", str(int(time.time()))]
    assert make_cases.main() == 0
    path = f"{remote.directory}/seeds.txt"
    remote.run(f"gunzip > {path}", data=gzip.compress(cases.read_bytes()))
    return path


@pytest.mark.parametrize("target", FUZZ_TARGETS)
def test_the_fuzzer_finds_no_fault_in_each_parser(remote, remote_seeds, target):
    """Changed inputs for each parser, with the checks of malloc(3): a read or a write out of
    bounds, a double free, or a broken check of a result stops the fuzzer."""
    seed = secrets.randbelow(2**31) + 1
    out = remote.run(
        f"cd {remote.directory}/collector && MALLOC_OPTIONS=S ./fuzz_slcollect run {target} {FUZZ_SECONDS} {seed} {remote_seeds} 2>&1;"
        f" echo exit=$?", check=False, timeout=FUZZ_SECONDS + 120)
    assert "exit=0" in out and "0 crashes" in out, f"seed {seed}: {out[-3000:]}"
    runs = int(out.split(f"fuzz {target}: ", 1)[1].split()[0])
    assert runs > 1000, out
    print([row for row in out.splitlines() if row.startswith(f"fuzz {target}: ")][0])


def test_the_live_collector_survives_the_network_fuzzer(c_collector, played, remote, remote_seeds):
    """Random bytes, changed sealed packets, valid keys with changed bodies and changed
    authentication lines, cut packets, and connections that close early, for a live collector
    with the checks of malloc(3). Each answer must be a sealed acceptance. After the run the
    collector is alive, takes a good upload, and has its descriptors and memory back."""
    collector = c_collector(environment="MALLOC_OPTIONS=S")
    names = " ".join(f"fz{i}" for i in range(60))
    collector.remote.run(
        f"cd {collector.base} && for n in {names}; do {remote.directory}/collector/slcollect key add -k {collector.store} $n"
        f" && {remote.directory}/collector/slcollect key limits -k {collector.store} -r 100000 -q 100000 $n >/dev/null; done > fuzz-keys.txt")
    time.sleep(1.5)  # the collector reads the store again when it changes
    descriptors = lambda: int(collector.remote.run(f"fstat -p {collector.pid} | wc -l").strip())  # noqa: E731
    before = descriptors()
    seconds = max(FUZZ_SECONDS * 3, 30)
    seed = secrets.randbelow(2**31) + 1
    out = collector.remote.run(
        f"cd {collector.base} && {remote.directory}/collector/fuzz_slcollect net 127.0.0.1 {collector.remote_port}"
        f" {collector.public.hex()} fuzz-keys.txt {seconds} {seed} {remote_seeds} 2>&1; echo exit=$?",
        check=False, timeout=seconds + 180)
    assert "exit=0" in out, f"seed {seed}: {out[-3000:]}"
    summary = out.split("fuzz net: ", 1)[1]
    packets, accepted = int(summary.split()[0]), int(summary.split(" accepted")[0].split()[-1])
    assert packets > 200 and accepted > 0, summary
    print("fuzz net: " + summary.strip().splitlines()[0])
    assert collector.remote.run(f"kill -0 {collector.pid} && echo up", check=False).strip() == "up", collector.log()[-3000:]
    deadline = time.monotonic() + 30  # an open connection closes after IDLE_SECONDS
    while descriptors() > before and time.monotonic() < deadline:
        time.sleep(1)
    assert descriptors() <= before, "each connection of the fuzzer is closed"
    rss_kb = int(collector.remote.run(f"ps -o rss= -p {collector.pid}").strip())
    assert rss_kb < 300 * 1024, f"the collector holds {rss_kb} kB after the run"
    header, lines = load(played)
    good = wire.encode_upload([{**header, "game_id": f"after-fuzz-{seed}"}, *lines], "test")
    assert post(collector.url, collector.keys["player-one"], collector.public, good)["stored"] is True
    log = collector.log()
    assert "out of memory" not in log and "result=accepted" in log, log[-2000:]


def test_as_root_the_collector_is_shut_in_its_chroot_as_its_user(remote, played, tmp_path):
    """Root starts the collector; it does chroot(2), becomes the user, and cannot become root
    again. Its data are written as that user, it takes an upload, and a chroot directory that
    a group can write stops it. This needs doas for the test account on the host."""
    if remote.run("doas -n true 2>/dev/null && echo yes", check=False).strip() != "yes":
        pytest.skip("the test account has no doas on the host (doas -n true): the chroot cannot be tested")
    program = f"{remote.directory}/collector/slcollect"
    root = f"{remote.directory}/jail"
    user = "nobody"
    port = 20000 + secrets.randbelow(20000)
    remote.run(f"doas install -d -o root -g wheel -m 755 {root} && doas install -d -o {user} -g wheel -m 700 {root}/data {root}/keys")
    public = bytes.fromhex(remote.run(f"doas {program} server-key new {root}/keys/server.key.txt").strip())
    line = remote.run(f"doas {program} key add -k {root}/keys/keys.key.txt player-one").strip()
    remote.run(f"doas chown {user} {root}/keys/keys.key.txt")
    key = keystore.parse_key_line(line)
    flags = (f"serve --user {user} --chroot {root} --data {root}/data --keys {root}/keys/keys.key.txt"
             f" --server-key {root}/keys/server.key.txt --bind 127.0.0.1 --port {port} --exempt-address 127.0.0.1")
    try:
        remote.run(f"doas {program} {flags}")  # it detaches after each check of its start
        time.sleep(1.0)
        pid = remote.run(f"pgrep -f 'port {port}'").strip()
        assert pid, "the collector runs"
        assert remote.run(f"ps -o user= -p {pid}").strip() == user
        # fstat(1) gives the root directory of a process that is in a chroot as the descriptor "root".
        shut_in = [row for row in remote.run(f"doas fstat -p {pid}").splitlines() if row.split()[3:4] == ["root"]]
        assert shut_in, "the collector is in a chroot"
        url, tunnel = open_tunnel(remote, port)
        try:
            header, lines = load(played)
            answer = post(url, key, public, wire.encode_upload([header, *lines], "test"))
            assert answer["stored"] is True
        finally:
            tunnel.terminate()
            tunnel.wait(timeout=10)
        owner = remote.run(f"doas stat -f %Su {root}/data/incoming/{header['game_id']}.jsonl").strip()
        assert owner == user, "the collector writes as its user"
        remote.run(f"doas kill {pid}")
        remote.run(f"doas chmod 775 {root}")
        out = remote.run(f"doas {program} {flags} 2>&1; echo exit=$?", check=False)
        assert "exit=1" in out and "no group and no other user can write" in out, out
    finally:
        remote.run(f"doas pkill -f 'port {port}'; doas rm -rf {root}", check=False)
