"""The guard of the collector: it finds senders that probe or fuzz the collector, and blocks them.

The collector does not trust a byte of an upload (owner, 2026-11-28). The checks of `wire`,
`server`, and `verify` refuse each bad packet. The guard counts the refusals and acts on them:

- An address gets points for each packet that the collector drops before the player key, each
  refused key or MAC, each nonce that comes a second time, and each upload of a key that the
  game client cannot make. At `ADDRESS_POINTS` points in `ADDRESS_WINDOW` seconds, the
  collector blocks the address: it closes each new connection from it with no byte. The block
  is `BLOCK_SECONDS[0]` the first time and longer each time after, to the last value.
- A key gets a strike for each upload with a good MAC that the game client cannot make: a body
  that is not in the form of the client, a part out of the bounds, a game that is not a save
  file, or an attempt to take a game_id. The key is real, so a strike is a strong sign: the
  key was stolen, or a person changed the client. At `KEY_STRIKES` strikes in `KEY_WINDOW`
  seconds, the collector suspends the key for `SUSPEND_SECONDS` (longer each time). The answer
  to a suspended key is 401, so the client stops.
- An IPv6 address counts as its /64 network, because one computer can have each address of
  its /64. An IPv4 address in IPv6 form counts as the IPv4 address.
- An exempt address (`--exempt-address`, a load test) gets points and events, and no block.

Each event goes to `DIR/security.jsonl` (`EVENTS_PER_MINUTE` at most, then one count line).
The file goes to `security.jsonl.1` at `SECURITY_LOG_BYTES`. The blocks and the suspensions
go to `DIR/blocks.json`, so a restart keeps them. The memory of the counts has a limit of
`MAX_SUBJECTS` addresses and keys.
"""

from __future__ import annotations

import ipaddress
import json
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

ADDRESS_POINTS = 20
ADDRESS_WINDOW = 600.0
BLOCK_SECONDS = (900.0, 3600.0, 4 * 3600.0, 86_400.0)
KEY_STRIKES = 3
KEY_WINDOW = 86_400.0
SUSPEND_SECONDS = (86_400.0, 3 * 86_400.0, 7 * 86_400.0)
# The points that a key strike gives to the address that sent it.
KEY_STRIKE_POINTS = 5
# A level of block goes back to zero after this time with no block.
LEVEL_FORGET = 7 * 86_400.0
EVENTS_PER_MINUTE = 600
SECURITY_LOG_BYTES = 50 * 1024 * 1024
MAX_SUBJECTS = 100_000
MAX_DETAIL = 200
_CONTROL = {c: f"\\x{c:02x}" for c in [*range(32), 127]}


def subject_of(address: str) -> str:
    """The subject of the counts for a network address: the address, or its /64 for IPv6."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return address.translate(_CONTROL)[:64]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, 64), strict=False))
    return str(ip)


def _short(text: str) -> str:
    return str(text).translate(_CONTROL)[:MAX_DETAIL]


class Guard:
    """The counts, the blocks, and the security log of one collector. Thread safe."""

    def __init__(self, data: Path, log: Callable[[str], None], exempt: frozenset[str] = frozenset()) -> None:
        self.data = Path(data)
        self._log = log
        self.exempt = frozenset(subject_of(a) for a in exempt)
        self._lock = threading.Lock()
        self._points: dict[str, deque[tuple[float, int]]] = {}
        self._strikes: dict[str, deque[float]] = {}
        self._blocks: dict[str, dict[str, dict[str, float]]] = {"address": {}, "key": {}}
        self._event_window = 0.0
        self._events_in_window = 0
        self.refused_connections = 0
        self._security_file = self.data / "security.jsonl"
        self._blocks_file = self.data / "blocks.json"
        self._read_blocks()

    # ------------------------------------------------------------ the files

    def _read_blocks(self) -> None:
        try:
            raw = json.loads(self._blocks_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for kind in ("address", "key"):
            entries = raw.get(kind)
            if not isinstance(entries, dict):
                continue
            for name, entry in list(entries.items())[:MAX_SUBJECTS]:
                if isinstance(name, str) and isinstance(entry, dict) and all(isinstance(entry.get(k), (int, float)) for k in ("until", "level", "last")):
                    self._blocks[kind][name] = {k: float(entry[k]) for k in ("until", "level", "last")}

    def _write_blocks(self) -> None:
        temporary = self._blocks_file.with_name(self._blocks_file.name + ".tmp")
        temporary.write_text(json.dumps(self._blocks, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self._blocks_file)

    def event(self, kind: str, now: float | None = None, **fields: Any) -> None:
        """One line of the security log, in the limit of `EVENTS_PER_MINUTE`."""
        now = time.time() if now is None else now
        with self._lock:
            self._event_locked(kind, now, fields)

    def _event_locked(self, kind: str, now: float, fields: dict[str, Any]) -> None:
        lines = []
        if now - self._event_window >= 60.0:
            skipped = self._events_in_window - EVENTS_PER_MINUTE
            self._event_window, self._events_in_window = now, 0
            if skipped > 0:
                lines.append({"time": round(now, 3), "event": "skipped", "count": skipped})
        self._events_in_window += 1
        if self._events_in_window <= EVENTS_PER_MINUTE:
            lines.append({"time": round(now, 3), "event": kind, **{k: _short(v) if isinstance(v, str) else v for k, v in fields.items()}})
        if not lines:
            return
        try:
            if self._security_file.exists() and self._security_file.stat().st_size > SECURITY_LOG_BYTES:
                os.replace(self._security_file, self._security_file.with_name(self._security_file.name + ".1"))
            with self._security_file.open("a", encoding="utf-8") as handle:
                for line in lines:
                    handle.write(json.dumps(line, sort_keys=True) + "\n")
        except OSError as exc:
            self._log(f"the security log does not write: {exc}")

    # ------------------------------------------------------------ the blocks

    def _active(self, kind: str, name: str, now: float) -> float:
        entry = self._blocks[kind].get(name)
        return entry["until"] if entry is not None and entry["until"] > now else 0.0

    def address_blocked(self, address: str, now: float | None = None) -> bool:
        """True when the collector must close a connection from this address with no byte."""
        now = time.time() if now is None else now
        subject = subject_of(address)
        with self._lock:
            if self._active("address", subject, now):
                self.refused_connections += 1
                return True
        return False

    def key_suspended(self, name: str, now: float | None = None) -> float:
        """The end of the suspension of a key, or 0."""
        now = time.time() if now is None else now
        with self._lock:
            return self._active("key", name, now)

    def _block(self, kind: str, name: str, steps: tuple[float, ...], now: float) -> float:
        old = self._blocks[kind].get(name)
        level = 0 if old is None or now - old["last"] > LEVEL_FORGET else int(old["level"]) + 1
        seconds = steps[min(level, len(steps) - 1)]
        self._blocks[kind][name] = {"until": now + seconds, "level": float(level), "last": now}
        self._write_blocks()
        return seconds

    def _prune(self, now: float) -> None:
        """The limit of the memory: forget the counts that are out of their windows first."""
        if len(self._points) > MAX_SUBJECTS:
            for name in [n for n, d in self._points.items() if not d or now - d[-1][0] > ADDRESS_WINDOW]:
                del self._points[name]
            while len(self._points) > MAX_SUBJECTS:
                del self._points[next(iter(self._points))]
        if len(self._strikes) > MAX_SUBJECTS:
            for name in [n for n, d in self._strikes.items() if not d or now - d[-1] > KEY_WINDOW]:
                del self._strikes[name]
            while len(self._strikes) > MAX_SUBJECTS:
                del self._strikes[next(iter(self._strikes))]
        for kind in ("address", "key"):
            if len(self._blocks[kind]) > MAX_SUBJECTS:
                for name in [n for n, e in self._blocks[kind].items() if e["until"] <= now and now - e["last"] > LEVEL_FORGET]:
                    del self._blocks[kind][name]

    # ------------------------------------------------------------ the counts

    def address_event(self, address: str, kind: str, points: int, detail: str = "", now: float | None = None) -> None:
        """Points for an address. At `ADDRESS_POINTS` in the window, a block."""
        now = time.time() if now is None else now
        subject = subject_of(address)
        alert = ""
        with self._lock:
            self._event_locked(kind, now, {"address": subject, "points": points, "detail": detail})
            if points <= 0 or self._active("address", subject, now):
                return
            window = self._points.setdefault(subject, deque())
            window.append((now, points))
            while window and now - window[0][0] > ADDRESS_WINDOW:
                window.popleft()
            total = sum(p for _, p in window)
            if total >= ADDRESS_POINTS:
                if subject in self.exempt:
                    alert = f"ALERT the exempt address {subject} has {total} points (no block): last {kind}"
                    window.clear()
                else:
                    seconds = self._block("address", subject, BLOCK_SECONDS, now)
                    window.clear()
                    self._event_locked("block", now, {"address": subject, "seconds": seconds, "points": total})
                    alert = f"ALERT the address {subject} is blocked for {int(seconds)} s: {total} points, last {kind}: {_short(detail)}"
            self._prune(now)
        if alert:
            self._log(alert)

    def key_event(self, name: str, address: str, kind: str, detail: str = "", now: float | None = None) -> None:
        """A strike for a key whose upload the client cannot make, and points for its address."""
        now = time.time() if now is None else now
        alerts = [f"ALERT the key {name} sent an upload that the game client cannot make ({kind}): {_short(detail)}"]
        with self._lock:
            self._event_locked(kind, now, {"key": name, "address": subject_of(address), "detail": detail})
            if not self._active("key", name, now):
                window = self._strikes.setdefault(name, deque())
                window.append(now)
                while window and now - window[0] > KEY_WINDOW:
                    window.popleft()
                if len(window) >= KEY_STRIKES:
                    seconds = self._block("key", name, SUSPEND_SECONDS, now)
                    window.clear()
                    self._event_locked("suspend", now, {"key": name, "seconds": seconds})
                    alerts.append(f"ALERT the key {name} is suspended for {int(seconds)} s: {KEY_STRIKES} strikes")
            self._prune(now)
        for alert in alerts:
            self._log(alert)
        self.address_event(address, kind, KEY_STRIKE_POINTS, f"key {name}", now)
