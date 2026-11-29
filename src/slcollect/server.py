"""The collector: a TCP listener that keeps the games that people played. It speaks no HTTP.

    sl-cli collect serve --data DIR --keys collect_keys.key.txt --server-key collector_server.key.txt

One connection carries one packet sealed to the public key of the collector (`wire`, protocol 3).
The collector sends no banner. It reads to the half close of the sender, opens the packet with
its private key, checks it, keeps the game, sends one sealed answer, and closes. It closes the
connection with no byte when the packet does not open into a game upload: a probe of HTTP,
TLS, SSH, or any other protocol, random bytes, or a packet sealed to another key.

For each packet that opens, the collector checks the bounds of the body, the key, the time, the
nonce, and the MAC, then the bounds of each line, plays the game again (`verify`), and writes it:

    DIR/games/<game_id>.jsonl        a game whose replay gives each recorded hash
    DIR/unverified/<game_id>.jsonl   a game whose replay does not (another package version)
    DIR/index.jsonl                  one line for each kept upload
    DIR/nonces.txt                   the nonces of the last 20 minutes

A game that a player resumed comes again with more lines. The collector keeps the longer file
when the older one is the start of it. The key store is read again when its file changes, so a
new key needs no restart.

The limits for a service on the Internet (security review, 2026-11-28):

- `MAX_CONNECTIONS` connections at one time and `MAX_PER_ADDRESS` from one address. The
  collector closes a connection past a limit at once. asyncio holds the connections, so a slow
  connection costs no thread.
- The packet must come in `READ_DEADLINE` seconds with no pause of `IDLE_SECONDS`, and it is
  `wire.MAX_PACKET` bytes at most.
- The packets that the collector holds in memory at one time are `MAX_BUFFERED_BYTES` at most.
- The collector parses the upload only after the player key, and only in a replay slot. The
  replays run in the threads of the collector, `REPLAYS` at one time (`--replays`, owner
  2026-11-28). A packet waits `REPLAY_WAIT` seconds for a replay slot at most. A replay stops
  at `verify.REPLAY_CPU_SECONDS` of processor time.
- The body must be in the exact form that the client writes (`wire.decode_upload`), and the
  authentication line must have exactly its four fields.
- One upload at a time for each key, `RATE_LIMIT` uploads a minute, and `QUOTA_BYTES` a day.
  A key can have other limits in its "limits" object in the store (`keys.key_limits`), for the
  load tests of the test key. `--exempt-address` takes one address out of `MAX_PER_ADDRESS`.
- A game that the replay does not verify counts against `UNVERIFIED_QUOTA_BYTES` a day too.
- No upload when the disk has less than `MIN_FREE_BYTES` free.
- One game_id belongs to the key that sent it first.
- The used nonces go to `DIR/nonces.txt`, so a restart does not let a captured packet go again.
- The index keeps a keyed hash of the network address (`address_hash`), not the address. The
  key is made from the private key of the collector, so one address gives one hash.
- At most `DROP_LOG_LIMIT` drop lines a minute go to the log, then one count. Each log line has
  no control character.
- The guard (`slcollect.guard`) counts each drop, each refused key, and each upload of a key
  that the client cannot make. It blocks an address and suspends a key past its limits, and it
  writes each event to `DIR/security.jsonl`. A blocked address gets no byte.

The status numbers in the sealed answer are the HTTP codes, because they are well known.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import Path
from typing import Any

from slcollect import keys as keystore
from slcollect import wire
from slcollect.guard import Guard
from slcollect.verify import GameRejected, GameTooCostly, Verifier

DEFAULT_PORT = wire.DEFAULT_PORT
# The uploads of one key in `RATE_WINDOW` seconds.
RATE_LIMIT = 10
RATE_WINDOW = 60.0
# The bytes that one key can send in `QUOTA_WINDOW` seconds.
QUOTA_BYTES = 256 * 1024 * 1024
QUOTA_WINDOW = 86_400.0
# The bytes of games that the replay does not verify, for one key in `QUOTA_WINDOW` seconds.
UNVERIFIED_QUOTA_BYTES = 32 * 1024 * 1024
# The replays at one time, in the threads of the collector (owner, 2026-11-28).
REPLAYS = 5
REPLAY_WAIT = 60.0
MIN_FREE_BYTES = 1024**3
MAX_CONNECTIONS = 256
MAX_PER_ADDRESS = 4
# The whole packet must come in `READ_DEADLINE` seconds, with no pause of `IDLE_SECONDS`.
READ_DEADLINE = 60.0
IDLE_SECONDS = 10.0
WRITE_SECONDS = 30.0
# The bytes of all of the packets that the collector reads at one time.
MAX_BUFFERED_BYTES = 256 * 1024 * 1024
# The threads that decrypt, check, and wait for a replay slot: more than `REPLAYS`.
WORKERS = 16
DROP_LOG_LIMIT = 20
GAME_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
STAMP = re.compile(r"[0-9]{1,12}")
NONCE = re.compile(r"[0-9a-f]{32}")
MAC = re.compile(r"[0-9a-f]{64}")
REFUSED_KEY = "the key is not known, it is revoked, or the MAC is not correct"
_CONTROL = {c: f"\\x{c:02x}" for c in [*range(32), 127]}


class KeyRefused(PermissionError):
    """A refused authentication, with the guard points of its address."""

    def __init__(self, message: str, points: int) -> None:
        super().__init__(message)
        self.points = points


def clean(text: str) -> str:
    """A log line with each control character as an escape, so a sender cannot add a line."""
    return text.translate(_CONTROL)


class Collector:
    """The state of the server: the keys, the nonces, the rates, and the data directory."""

    def __init__(
        self,
        data: Path,
        key_store: Path,
        server_private: bytes,
        scenarios: frozenset[str],
        log=print,
        replays: int = REPLAYS,
        exempt: frozenset[str] = frozenset(),
    ) -> None:
        self.data = Path(data)
        self.server_private = server_private
        self.key_store = Path(key_store)
        self.replays = Verifier(scenarios)
        self.replay_slots = max(1, replays)
        self._log = log
        self.dropped = 0
        self._drop_window = 0.0
        self._drops_in_window = 0
        self._keys: dict[str, dict[str, Any]] = {}
        self._keys_mtime: float | None = None
        self._nonces: dict[str, float] = {}
        self._rates: dict[str, deque[float]] = {}
        self._bytes: dict[str, deque[tuple[float, int]]] = {}
        self._unverified: dict[str, deque[tuple[float, int]]] = {}
        self._address_key = hmac.new(server_private, b"squad-leader-collector/address", "sha256").digest()
        self._busy: dict[str, int] = {}
        self._lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._replays = threading.BoundedSemaphore(self.replay_slots)
        for part in ("games", "unverified"):
            (self.data / part).mkdir(parents=True, exist_ok=True)
        self.guard = Guard(self.data, self.log, exempt)
        self._owners = self._read_index()
        self._nonce_file = self.data / "nonces.txt"
        self._read_nonces()

    def log(self, line: str) -> None:
        self._log(clean(line))

    def log_drop(self, address: str, why: str, now: float | None = None) -> None:
        """Count a drop. The first `DROP_LOG_LIMIT` of each minute go to the log, then a count."""
        now = time.monotonic() if now is None else now
        with self._lock:
            self.dropped += 1
            if now - self._drop_window >= 60.0:
                skipped = self._drops_in_window - DROP_LOG_LIMIT
                self._drop_window, self._drops_in_window = now, 0
                if skipped > 0:
                    self.log(f"{skipped} more drops in the last minute")
            self._drops_in_window += 1
            show = self._drops_in_window <= DROP_LOG_LIMIT
        if show:
            self.log(f"{address} dropped: {why}")
        self.guard.address_event(address, "drop", 1, why)

    def address_hash(self, address: str) -> str:
        return hmac.new(self._address_key, address.encode("utf-8", "replace"), "sha256").hexdigest()[:16]

    def _read_index(self) -> dict[str, str]:
        """The key of each kept game_id, from the index. An index line from before 2026-11-28 has
        the network address; the collector writes the index again with its hash."""
        owners: dict[str, str] = {}
        index = self.data / "index.jsonl"
        if not index.exists():
            return owners
        rows, changed = [], False
        for line in index.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                owners.setdefault(str(row["game_id"]), str(row["key"]))
            except (ValueError, KeyError, TypeError):
                rows.append(line)
                continue
            if "address" in row:
                row["address_hash"] = self.address_hash(str(row.pop("address")))
                changed = True
            rows.append(json.dumps(row, sort_keys=True))
        if changed:
            temporary = index.with_name(index.name + ".tmp")
            temporary.write_text("".join(r + "\n" for r in rows), encoding="utf-8")
            os.replace(temporary, index)
        return owners

    def _read_nonces(self, now: float | None = None) -> None:
        """The nonces of the last `2 * SKEW_SECONDS`, from the file. The file is written again short."""
        now = time.time() if now is None else now
        try:
            text = self._nonce_file.read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError):
            text = ""
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and STAMP.fullmatch(parts[0]) and NONCE.fullmatch(parts[1]) and now - int(parts[0]) <= 2 * wire.SKEW_SECONDS:
                self._nonces[parts[1]] = float(parts[0])
        temporary = self._nonce_file.with_name(self._nonce_file.name + ".tmp")
        temporary.write_text("".join(f"{int(t)} {n}\n" for n, t in self._nonces.items()), encoding="ascii")
        os.replace(temporary, self._nonce_file)

    # ------------------------------------------------------------------ the key

    def _secret(self, name: str) -> bytes | None:
        with self._lock:
            try:
                mtime = self.key_store.stat().st_mtime
            except OSError:
                mtime = None
            if mtime != self._keys_mtime:
                try:
                    self._keys = keystore.load_store(self.key_store) if mtime is not None else {}
                    self._keys_mtime = mtime
                except keystore.KeyStoreError as exc:
                    # A store in the middle of a write, or a broken one: keep the last good keys.
                    self.log(f"the key store does not read, the collector keeps the last keys: {exc}")
            return keystore.active_secret(self._keys, name)

    def limits(self, name: str) -> tuple[int, int, int, int]:
        """The rate, the concurrent uploads, the daily bytes, and the daily unverified bytes of a key."""
        with self._lock:
            own = keystore.key_limits(self._keys, name)
        mb = 1024 * 1024
        return (
            own.get("rate", RATE_LIMIT),
            own.get("concurrent", 1),
            own["quota_mb"] * mb if "quota_mb" in own else QUOTA_BYTES,
            own["unverified_mb"] * mb if "unverified_mb" in own else UNVERIFIED_QUOTA_BYTES,
        )

    def authenticate(self, auth: dict[str, str], body: bytes, now: float | None = None) -> str:
        """The key name of a request whose MAC, time, and nonce are good, or a `PermissionError`.
        An unknown key and a false MAC give the same message, so a sender cannot find the names."""
        now = time.time() if now is None else now
        name = auth.get("key")
        stamp = auth.get("time") or ""
        nonce = auth.get("nonce") or ""
        mac = auth.get("mac") or ""
        if not wire.valid_key_name(name) or not NONCE.fullmatch(nonce) or not MAC.fullmatch(mac):
            raise KeyRefused(REFUSED_KEY, 2)
        if not STAMP.fullmatch(stamp) or abs(int(stamp) - now) > wire.SKEW_SECONDS:
            raise KeyRefused("the time of the request is not near the time of the collector", 1)
        secret = self._secret(name)
        expected = wire.mac_of(secret or b"\0" * 32, name, stamp, nonce, body)
        if not hmac.compare_digest(expected, mac) or secret is None:
            raise KeyRefused(REFUSED_KEY, 2)
        until = self.guard.key_suspended(name, now)
        if until:
            raise KeyRefused(f"the key is suspended to {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(until))}", 0)
        rate_limit, concurrent, quota, _ = self.limits(name)
        with self._lock:
            for old in [n for n, t in self._nonces.items() if now - t > 2 * wire.SKEW_SECONDS]:
                del self._nonces[old]
            if nonce in self._nonces:
                raise KeyRefused("the nonce was used before", 5)
            self._nonces[nonce] = now
            with self._nonce_file.open("a", encoding="ascii") as handle:
                handle.write(f"{int(now)} {nonce}\n")
            # An upload of this key in progress refuses the packet before the rate and the quota
            # count it, so a refused packet does not use the budget of the key.
            if self._busy.get(name, 0) >= concurrent:
                raise OverflowError("the collector has an upload of this key in progress")
            sent = self._rates.setdefault(name, deque())
            while sent and now - sent[0] > RATE_WINDOW:
                sent.popleft()
            if len(sent) >= rate_limit:
                raise OverflowError(f"more than {rate_limit} uploads in {int(RATE_WINDOW)} s")
            used = self._bytes.setdefault(name, deque())
            while used and now - used[0][0] > QUOTA_WINDOW:
                used.popleft()
            if sum(n for _, n in used) + len(body) > quota:
                raise OverflowError(f"more than {quota // (1024 * 1024)} MB in one day")
            sent.append(now)
            used.append((now, len(body)))
            self._busy[name] = self._busy.get(name, 0) + 1  # `accept` takes it away at its end
        return name

    # ---------------------------------------------------------------- the game

    def accept(self, name: str, body: bytes, address: str = "") -> tuple[int, dict[str, Any]]:
        """Check and keep one upload. Gives the status and the answer."""
        try:
            if shutil.disk_usage(self.data).free < MIN_FREE_BYTES:
                self.log(f"upload from {name} refused: less than {MIN_FREE_BYTES} bytes free")
                return HTTPStatus.INSUFFICIENT_STORAGE, {"error": "the collector has no space; send again later"}
            if not self._replays.acquire(timeout=REPLAY_WAIT):
                return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "the collector is busy; send again later"}
            try:
                return self._accept(name, body, address)
            finally:
                self._replays.release()
        finally:
            with self._lock:
                left = self._busy.get(name, 1) - 1
                if left > 0:
                    self._busy[name] = left
                else:
                    self._busy.pop(name, None)

    def _accept(self, name: str, body: bytes, address: str) -> tuple[int, dict[str, Any]]:
        try:
            package, game = wire.decode_upload(body)
        except wire.WireError as exc:
            self.guard.key_event(name, address, "bad-body", str(exc))
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        header = game[0]
        game_id = header.get("game_id") if isinstance(header, dict) else None
        if not isinstance(game_id, str) or not GAME_ID.fullmatch(game_id):
            self.guard.key_event(name, address, "bad-game-id", repr(game_id)[:80])
            return HTTPStatus.BAD_REQUEST, {"error": "the game has no valid game_id"}
        try:
            result = self.replays.check(game)
        except GameTooCostly as exc:
            # A real game can be long, so no strike; the event is in the security log.
            self.guard.event("replay-too-costly", key=name, game_id=game_id, detail=str(exc))
            self.log(f"upload {game_id} from {name} refused: {exc}")
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)}
        except GameRejected as exc:
            self.guard.key_event(name, address, "not-a-game", str(exc))
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)}
        folder = "games" if result.verified else "unverified"
        if not result.verified:
            now = time.time()
            unverified_quota = self.limits(name)[3]
            with self._lock:
                used = self._unverified.setdefault(name, deque())
                while used and now - used[0][0] > QUOTA_WINDOW:
                    used.popleft()
                if sum(n for _, n in used) + len(body) > unverified_quota:
                    self.log(f"upload {game_id} from {name} refused: the daily quota of games that are not verified")
                    return HTTPStatus.TOO_MANY_REQUESTS, {
                        "error": f"more than {unverified_quota // (1024 * 1024)} MB of games that are not verified in one day",
                        "verified": False,
                        "reason": result.reason,
                    }
                used.append((now, len(body)))
        with self._store_lock:
            owner = self._owners.get(game_id)
            if owner is not None and owner != name:
                self.guard.key_event(name, address, "game-id-of-another-key", game_id)
                status, answer = HTTPStatus.CONFLICT, {"stored": False, "game_id": game_id, "error": "the collector has another game with this game_id"}
            else:
                status, answer = self._store(folder, game_id, game)
            if status == HTTPStatus.OK and answer.get("stored"):
                self._owners[game_id] = name
                record = {
                    "received": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "key": name,
                    "address_hash": self.address_hash(address),
                    "package": package,
                    "folder": folder,
                    **asdict(result),
                }
                with (self.data / "index.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, sort_keys=True) + "\n")
        answer.update({"verified": result.verified, "game_over": result.game_over, "reason": result.reason})
        self.log(
            f"upload {game_id} from {name}: {result.commands} commands, {result.human_commands} of a person, "
            f"{'verified' if result.verified else 'not verified: ' + result.reason}, {answer.get('note', answer.get('error', 'kept'))}"
        )
        return status, answer

    def _store(self, folder: str, game_id: str, game: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        text = "".join(json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n" for line in game)
        path = self.data / folder / f"{game_id}.jsonl"
        for other in ("games", "unverified"):
            old_path = self.data / other / f"{game_id}.jsonl"
            if not old_path.exists():
                continue
            old = old_path.read_text(encoding="utf-8")
            if old == text:
                return HTTPStatus.OK, {"stored": False, "game_id": game_id, "note": "the collector has this game"}
            if not text.startswith(old) or len(text) <= len(old):
                return HTTPStatus.CONFLICT, {"stored": False, "game_id": game_id, "error": "the collector has another game with this game_id"}
            old_path.unlink()
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
        return HTTPStatus.OK, {"stored": True, "game_id": game_id}


    # ------------------------------------------------------------ one packet

    def process(self, packet: bytes, address: str) -> bytes | None:
        """The sealed answer to one packet, or None for a drop. It runs in a worker thread."""
        try:
            plaintext, key = wire.open_request(self.server_private, packet)
            auth, body = wire.decode_request(plaintext)
        except wire.WireError as exc:
            self.log_drop(address, str(exc))
            return None
        if not wire.looks_like_upload(body):
            self.log_drop(address, "the opened body is not a game upload")
            return None
        try:
            name = self.authenticate(auth, body)
        except KeyRefused as exc:
            self.guard.address_event(address, "key-refused", exc.points, f"{auth.get('key', '')!r}: {exc}"[:200])
            return wire.seal_answer(key, {"status": int(HTTPStatus.UNAUTHORIZED), "error": str(exc)})
        except OverflowError as exc:
            return wire.seal_answer(key, {"status": int(HTTPStatus.TOO_MANY_REQUESTS), "error": str(exc)})
        try:
            status, answer = self.accept(name, body, address)
        except Exception as exc:  # a defect must not stop the server; the player sends again later
            self.log(f"upload from {name} failed: {exc!r}")
            self.guard.event("defect", key=name, address=address, detail=repr(exc))
            status, answer = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "the collector could not keep the game"}
        return wire.seal_answer(key, {**answer, "status": int(status)})


class CollectorServer:
    """The TCP listener: one packet in, one sealed answer out, then the close. No banner, no HTTP.

    asyncio holds the connections, so a slow or idle connection costs no thread. The decryption,
    the checks, and the replay run in a pool of `WORKERS` threads.
    """

    def __init__(self, collector: Collector, bind: str, port: int, exempt: frozenset[str] = frozenset()) -> None:
        self.collector = collector
        self.exempt = exempt
        self._open = 0
        self._buffered = 0
        self._by_address: dict[str, int] = {}
        self._pool = ThreadPoolExecutor(max_workers=max(WORKERS, 2 * collector.replay_slots), thread_name_prefix="collect")
        self._loop = asyncio.new_event_loop()
        self._server = self._loop.run_until_complete(
            asyncio.start_server(self._connection, bind, port, backlog=128, reuse_address=True)
        )
        self.server_address = self._server.sockets[0].getsockname()[:2]

    async def _read_packet(self, reader: asyncio.StreamReader) -> bytes | None:
        """The bytes to the half close of the sender, or None when the sender sends too much or
        stops for `IDLE_SECONDS`."""
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                chunk = await asyncio.wait_for(reader.read(65536), IDLE_SECONDS)
                if not chunk:
                    return b"".join(chunks)
                total += len(chunk)
                self._buffered += len(chunk)
                if total > wire.MAX_PACKET or self._buffered > MAX_BUFFERED_BYTES:
                    return None
                chunks.append(chunk)
        finally:
            self._buffered -= total

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername") or ("?", 0)
        address = str(peer[0])
        if self.collector.guard.address_blocked(address):
            writer.transport.abort()
            return
        per_address_full = address not in self.exempt and self._by_address.get(address, 0) >= MAX_PER_ADDRESS
        if self._open >= MAX_CONNECTIONS or per_address_full:
            self.collector.log_drop(address, "the connection limit")
            writer.transport.abort()
            return
        self._open += 1
        self._by_address[address] = self._by_address.get(address, 0) + 1
        try:
            try:
                packet = await asyncio.wait_for(self._read_packet(reader), READ_DEADLINE)
            except (TimeoutError, ConnectionError, OSError):
                packet = None
            if packet is None or len(packet) <= wire.SEAL_OVERHEAD:
                self.collector.log_drop(address, "no packet of a valid length" if packet is not None else "too slow, too long, or broken")
                return
            answer = await self._loop.run_in_executor(self._pool, self.collector.process, packet, address)
            if answer is not None:
                writer.write(answer)
                await asyncio.wait_for(writer.drain(), WRITE_SECONDS)
        except (TimeoutError, ConnectionError, OSError):
            pass
        finally:
            self._open -= 1
            left = self._by_address.get(address, 1) - 1
            if left > 0:
                self._by_address[address] = left
            else:
                self._by_address.pop(address, None)
            writer.close()

    def serve_forever(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._server.serve_forever())
        except asyncio.CancelledError:
            pass

    def shutdown(self) -> None:
        """Stop `serve_forever` from another thread."""
        self._loop.call_soon_threadsafe(self._server.close)

    def server_close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def scenario_names() -> frozenset[str]:
    """The scenarios that the package can play: each scenario file of `sldata`."""
    from importlib import resources

    folder = resources.files("sldata").joinpath("scenarios")
    return frozenset(p.name[: -len(".json")] for p in folder.iterdir() if p.name.endswith(".json"))


def make_server(
    data: Path,
    key_store: Path,
    server_private: bytes,
    bind: str = "0.0.0.0",
    port: int = DEFAULT_PORT,
    log=print,
    exempt: frozenset[str] = frozenset(),
    replays: int = REPLAYS,
) -> CollectorServer:
    collector = Collector(data, key_store, server_private, scenario_names(), log, replays, exempt)
    return CollectorServer(collector, bind, port, exempt)
