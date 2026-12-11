"""Copy the collector of played games to its OpenBSD host, from this workstation.

    python tools/collect_deploy.py HOST            stage the copy on HOST (user@host or host)

One ssh connection (your ssh keys, as for any login) copies a tar of `collector/` (the C
sources), the service files, and docs/COLLECTOR.md to `~/squad_leader_collect` on the host.
Then run on the host:

    doas sh ~/squad_leader_collect/tools/collect_service.sh install    the first time
    doas sh ~/squad_leader_collect/tools/collect_service.sh update     after that

The host needs only its base system: the install builds `slcollect` with cc and make, runs
its tests, and installs it (owner, 2026-12-09: no Python on the host). The keys stay on the
host: the private key of the collector is made there at the first install, and the keys of
the players are made there (`slcollect key add`, or the key issuer). No key goes in the tar.

The collector answers only an accepted upload (`slcollect.wire`), so there is no ping. Check
it with: sl-cli collect send --key <player file>, or `collect_service.sh status` on the host.
"""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from farm_deploy import USER, _add  # noqa: E402 - the same tar rules as the farm

FILES = (
    "tools/collect_service.sh",
    "tools/collect_service/rc.d/slcollect",
    "tools/collect_service/rc.d/slissuer",
    "tools/collect_service/login.conf.slcollect",
    "tools/collect_service/login.conf.slissuer",
    "tools/collect_service/slcollect.pf",
    "docs/COLLECTOR.md",
)
# The sources of the C program. The case generator of the workstation (make_cases.py) does not go.
SOURCE_SUFFIXES = (".c", ".h")
SOURCE_NAMES = ("Makefile",)
REMOTE = (
    "rm -rf squad_leader_collect && mkdir -p squad_leader_collect && tar -xzf - -C squad_leader_collect"
    + " && echo 'staged. Run: doas sh ~/squad_leader_collect/tools/collect_service.sh install (first time) or update'"
)


def collector_files(root: Path = ROOT) -> list[str]:
    """The files of `collector/` that the host builds."""
    found = []
    for path in sorted((root / "collector").rglob("*")):
        if path.is_file() and (path.suffix in SOURCE_SUFFIXES or path.name in SOURCE_NAMES):
            rel = path.relative_to(root).as_posix()
            if ".key." in path.name:
                raise RuntimeError(f"a key file in collector/: {rel}")
            found.append(rel)
    return found


def archive(root: Path = ROOT) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for rel in (*collector_files(root), *FILES):
            _add(tar, root / rel, rel)
    return buffer.getvalue()


def main(argv: list[str] | None = None) -> int:
    hosts = [a for a in (sys.argv[1:] if argv is None else argv) if not a.startswith("--")]
    if not hosts:
        print("usage: python tools/collect_deploy.py HOST [HOST ...]", file=sys.stderr)
        return 2
    data = archive()
    failed = []
    for host in hosts:
        target = host if "@" in host else f"{USER}@{host}"
        print(f"== {target}", flush=True)
        try:
            done = subprocess.run(["ssh", target, REMOTE], input=data, timeout=900)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"ERROR {host}: {exc}", file=sys.stderr)
            failed.append(host)
            continue
        if done.returncode != 0:
            print(f"ERROR {host}: exit {done.returncode}", file=sys.stderr)
            failed.append(host)
    if failed:
        print(f"failed: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
