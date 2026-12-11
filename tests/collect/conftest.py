"""The parts that the tests of the collection share: real host games with a save file, and the
C collector (`collector/`) on an OpenBSD host.

The C collector tests run only when the environment names an OpenBSD host:

    SL_COLLECT_TEST_HOST=user@host            the host, by ssh (a user with no special rights)
    SL_COLLECT_TEST_SSH_KEY=~/.ssh/id_...     the ssh key, if it is not the default key

The fixture copies `collector/` to a temporary directory of the host, builds it with the
`make` and `cc` of the base system, and runs its unit tests. Each collector of a test runs
on 127.0.0.1 of the host as the ssh user. An ssh tunnel takes the uploads of the real game
client (`slcollect.client`) to it. The fixture removes the directory at the end.
"""

from __future__ import annotations

import io
import os
import secrets
import socket
import subprocess
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from slagents.base import decide
from slagents.registry import build_engine, make_agent
from slcollect import keys as keystore
from slhost.server import SOURCE_HUMAN, Host

SCENARIO = "s01_guards_counterattack"
ROOT = Path(__file__).resolve().parents[2]


def play_game(save_dir: Path, commands: int, human_player: int | None = 0, seed: int = 3) -> Path:
    """A host game of `commands` commands; the commands of `human_player` have the source human.
    The person's commands are the commands of a scripted agent applied with the source
    `human`, which is what the host records for a click."""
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


def go_on(path: Path, commands: int, seed: int = 3) -> None:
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
    return play_game(tmp_path_factory.mktemp("saves"), 80)


# ------------------------------------------------------------------ the OpenBSD host


class RemoteError(RuntimeError):
    """A command on the test host that did not succeed."""


@dataclass
class Remote:
    host: str
    ssh_key: str | None
    directory: str = ""

    def ssh_args(self) -> list[str]:
        args = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
        if self.ssh_key:
            args += ["-i", os.path.expanduser(self.ssh_key)]
        return args

    def run(self, command: str, data: bytes | None = None, check: bool = True, timeout: float = 300) -> str:
        done = subprocess.run([*self.ssh_args(), self.host, command], input=data, capture_output=True, timeout=timeout)
        if check and done.returncode != 0:
            raise RemoteError(f"{command!r} gave {done.returncode}: {done.stdout.decode(errors='replace')[-2000:]} {done.stderr.decode(errors='replace')[-2000:]}")
        return done.stdout.decode("utf-8", errors="replace")

    @property
    def user(self) -> str:
        return self.host.split("@", 1)[0] if "@" in self.host else os.environ.get("USER", "")

    @property
    def hostname(self) -> str:
        return self.host.split("@", 1)[-1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def open_tunnel(remote: Remote, remote_port: int) -> tuple[str, subprocess.Popen]:
    """An ssh tunnel from a free local port to 127.0.0.1:remote_port of the host. The check of
    the tunnel is one empty connection to the collector."""
    local = _free_port()
    tunnel = subprocess.Popen(
        [*remote.ssh_args(), "-N", "-o", "ExitOnForwardFailure=yes", "-L", f"127.0.0.1:{local}:127.0.0.1:{remote_port}", remote.host],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while True:
        try:
            with socket.create_connection(("127.0.0.1", local), timeout=2):
                break
        except OSError:
            if time.monotonic() > deadline or tunnel.poll() is not None:
                tunnel.terminate()
                raise RemoteError("the ssh tunnel did not open") from None
            time.sleep(0.3)
    time.sleep(0.5)
    return f"127.0.0.1:{local}", tunnel


@dataclass
class CCollector:
    """One `slcollect serve` on 127.0.0.1 of the host, and the tunnel to it."""

    remote: Remote
    name: str
    exempt: bool
    url: str = ""
    public: bytes = b""
    pid: int = 0
    remote_port: int = 0
    tunnel: subprocess.Popen | None = None
    keys: dict[str, keystore.PlayerKey] = field(default_factory=dict)
    flags: str = ""  # more arguments of `slcollect serve`
    environment: str = ""  # for example MALLOC_OPTIONS=S

    @property
    def base(self) -> str:
        return f"{self.remote.directory}/{self.name}"

    @property
    def store(self) -> str:
        return f"{self.base}/keys.key.txt"

    @property
    def data(self) -> str:
        return f"{self.base}/data"

    def slcollect(self, arguments: str, check: bool = True) -> str:
        return self.remote.run(f"cd {self.base} && {self.remote.directory}/collector/slcollect {arguments}", check=check)

    def add_key(self, name: str) -> keystore.PlayerKey:
        key = keystore.parse_key_line(self.slcollect(f"key add -k {self.store} {name}").strip())
        self.keys[name] = key
        return key

    def start(self) -> None:
        # A random port can be in use on the host (for example the source port of a
        # connection of the network fuzzer): then the collector stops, and a new port is tried.
        exempt = " --exempt-address 127.0.0.1" if self.exempt else ""
        for _attempt in range(5):
            self.remote_port = 20000 + secrets.randbelow(20000)
            self.pid = int(
                self.remote.run(
                    f"cd {self.base} && ({self.environment} nohup {self.remote.directory}/collector/slcollect serve --data {self.data} --keys {self.store}"
                    f" --server-key {self.base}/server.key.txt --bind 127.0.0.1 --port {self.remote_port}{exempt}"
                    f" --no-chroot --foreground{self.flags}"
                    f" >> {self.base}/serve.log 2>&1 & echo $!)"
                ).strip()
            )
            deadline = time.monotonic() + 20
            while f"listens on port {self.remote_port} " not in self.log():
                if f"port {self.remote_port}: Address already in use" in self.log():
                    break
                if time.monotonic() > deadline:
                    raise RemoteError(f"the collector did not start: {self.log()}")
                time.sleep(0.3)
            else:
                break
        else:
            raise RemoteError(f"the collector found no free port: {self.log()}")
        self.url, self.tunnel = open_tunnel(self.remote, self.remote_port)

    def stop(self) -> None:
        if self.pid:
            self.remote.run(f"kill {self.pid}", check=False)
            deadline = time.monotonic() + 10
            while self.remote.run(f"kill -0 {self.pid} 2>/dev/null && echo up", check=False).strip() == "up":
                if time.monotonic() > deadline:
                    raise RemoteError(f"the collector {self.pid} did not stop")
                time.sleep(0.3)
            self.pid = 0
        if self.tunnel is not None:
            self.tunnel.terminate()
            self.tunnel.wait(timeout=10)
            self.tunnel = None

    def log(self) -> str:
        return self.remote.run(f"cat {self.base}/serve.log 2>/dev/null", check=False)

    def read(self, relative: str) -> str:
        return self.remote.run(f"cat {self.data}/{relative} 2>/dev/null", check=False)


def _collector_tar() -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for path in sorted((ROOT / "collector").rglob("*")):
            if path.is_file() and path.suffix in (".c", ".h", "") and "__pycache__" not in path.parts:
                tar.add(path, arcname=str(path.relative_to(ROOT)).replace(os.sep, "/"))
    return stream.getvalue()


@pytest.fixture(scope="session")
def remote() -> Remote:
    host = os.environ.get("SL_COLLECT_TEST_HOST")
    if not host:
        pytest.skip("set SL_COLLECT_TEST_HOST=user@host of an OpenBSD host to build and test the C collector")
    target = Remote(host, os.environ.get("SL_COLLECT_TEST_SSH_KEY"))
    if target.run("uname -s").strip() != "OpenBSD":
        pytest.fail(f"{host} is not an OpenBSD host")
    target.directory = target.run("mktemp -d /tmp/slcollect-test.XXXXXXXX").strip()
    try:
        target.run(f"tar xf - -C {target.directory}", data=_collector_tar())
        built = target.run(f"cd {target.directory}/collector && make slcollect test_slcollect fuzz_slcollect 2>&1")
        assert "warning:" not in built, f"the C code gives a compiler warning:\n{built}"
        target.run(f"cd {target.directory}/collector && MALLOC_OPTIONS=S ./test_slcollect test")
        yield target
    finally:
        target.run(f"rm -rf {target.directory}", check=False)


@pytest.fixture()
def c_collector(remote, request):
    """A new C collector with one key, `player-one`, on the host."""
    made: list[CCollector] = []

    def make(exempt: bool = True, flags: str = "", environment: str = "") -> CCollector:
        name = f"c{len(made)}-{secrets.token_hex(3)}"
        collector = CCollector(remote, name, exempt, flags=flags, environment=environment)
        remote.run(f"mkdir -p {collector.base}")
        collector.public = bytes.fromhex(collector.slcollect(f"server-key new {collector.base}/server.key.txt").strip())
        collector.add_key("player-one")
        collector.start()
        made.append(collector)
        return collector

    yield make
    for collector in made:
        collector.stop()
