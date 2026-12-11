"""`sl-cli collect`: the collection of the games that people played (`slcollect`).

    sl-cli collect send                  send the saved games of this computer now
    sl-cli collect verify --data DIR     play again each game of a copy of the collector data
    sl-cli collect status --data DIR     the counts of a copy of the collector data

The collector, the key store, the key pair of the collector, and the key issuer of the website
are the C program `slcollect` on the collector host (`collector/`, docs/COLLECTOR.md). The
host has no Python (owner, 2026-12-09):

    doas -u _slcollect slcollect key add NAME       a key for one player; gives the key line
    doas -u _slcollect slcollect key revoke NAME
    doas -u _slcollect slcollect server-key show /var/slcollect/keys/collector_server.key.txt

The public key of the collector goes into the game: `settings.DEFAULT_COLLECTOR_PUBLIC_KEY`,
`collector.json`, or `SL_COLLECTOR_KEY`.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from slcollect import keys as keystore
from slcollect import settings as player_settings


def _send(args: Any) -> int:
    from slcollect.client import send_pending

    found = Path(args.key) if args.key else player_settings.key_file()
    if found is None:
        print(f"no key file: put {keystore.PLAYER_FILE} in {player_settings.data_dir()} or give --key")
        return 1
    key = keystore.read_player_file(found)
    public = keystore.parse_public_key(args.server_key) if args.server_key else player_settings.collector_public_key()
    url = args.url or player_settings.collector_url(player_settings.load_settings())
    save_dir = Path(args.save_dir) if args.save_dir else player_settings.games_dir()
    report = send_pending(save_dir, url, key, public, player_settings.data_dir() / "sent.json", player_settings.package_version(), quiet_seconds=args.quiet)
    print(f"{url}: {report.text()}")
    for line in report.refused + report.errors:
        print(f"  {line}")
    return 0 if not report.stopped else 1


def _verify(args: Any) -> int:
    from slcollect.verify import verify_directory

    data = Path(args.data)
    if not (data / "incoming").is_dir():
        print(f"{data} has no incoming/ directory: copy the data directory of the collector first")
        return 1
    counts = verify_directory(data, log=lambda line: print(f"  {line}"))
    print(f"{data}: {counts['verified']} verified, {counts['unverified']} not verified, {counts['refused']} refused, {counts['same']} checked before")
    return 0


def _status(args: Any) -> int:
    data = Path(args.data)
    rows = []
    for name in ("index.jsonl", "verified.jsonl"):
        path = data / name
        if path.exists():
            rows.append([json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])
        else:
            rows.append([])
    uploads, checked = rows
    by_key = Counter(r["key"] for r in uploads)
    folders = Counter(r["folder"] for r in checked)
    print(f"{len(uploads)} uploads kept; checked: {folders.get('games', 0)} verified, {folders.get('unverified', 0)} not verified, {folders.get('refused', 0)} refused")
    for name, n in sorted(by_key.items()):
        print(f"  key {name:24s} {n}")
    return 0


def run(args: Any) -> int:
    return {"send": _send, "verify": _verify, "status": _status}[args.collect_command](args)


def add_parser(subparsers: Any) -> None:
    p = subparsers.add_parser("collect", help="the collection of the games that people played, for the training")
    sub = p.add_subparsers(dest="collect_command", required=True)
    u = sub.add_parser("send", help="send the saved games of this computer to the collector")
    u.add_argument("--url", default=None, help="the collector address, HOST:PORT (default: the address of the game)")
    u.add_argument("--key", default=None, help="the player key file")
    u.add_argument("--server-key", default=None, help="the public key of the collector, 64 hex digits (default: the key in the game)")
    u.add_argument("--save-dir", default=None, help="the save directory (default: the data directory of the game)")
    u.add_argument("--quiet", type=float, default=30.0, help="skip a file that changed in the last seconds")
    v = sub.add_parser("verify", help="play again each game of a copy of the collector data (DIR/incoming)")
    v.add_argument("--data", default="collected", help="the copy of the data directory of the collector")
    t = sub.add_parser("status", help="the counts of a copy of the collector data")
    t.add_argument("--data", default="collected")
    p.set_defaults(func=run)
