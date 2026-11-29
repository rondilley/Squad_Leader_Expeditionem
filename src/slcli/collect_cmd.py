"""`sl-cli collect`: the collection of the games that people played (`slcollect`).

    sl-cli collect key add NAME          a key for one player; gives the player file
    sl-cli collect key revoke NAME       the collector refuses that key from now on
    sl-cli collect key list
    sl-cli collect key limits NAME --rate N --concurrent N --quota-mb N --unverified-mb N
                                         other limits for one key (a test key); none = defaults
    sl-cli collect server-key new        the key pair of the collector; gives the public key
    sl-cli collect server-key show       the public key of the collector key file
    sl-cli collect serve --data DIR      the collector (on tars.uberadmin.com at first)
    sl-cli collect send                  send the saved games of this computer now
    sl-cli collect status --data DIR     the counts of the kept games

The key store is `collect_keys.key.txt` (the name keeps it out of the tree). Give the player
file (`collect.key.txt`) to the player, who puts it next to the game program or in the data
directory of the game.

The private key of the collector (`collector_server.key.txt`) stays on the collector. Its public
key goes into the game: `settings.DEFAULT_COLLECTOR_PUBLIC_KEY`, `collector.json`, or
`SL_COLLECTOR_KEY`.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from slcollect import keys as keystore
from slcollect import settings as player_settings

DEFAULT_STORE = "collect_keys.key.txt"


def _key(args: Any) -> int:
    store = Path(args.keys)
    if args.key_action in ("add", "revoke", "limits") and not args.name:
        raise ValueError(f"sl-cli collect key {args.key_action} needs the name of the key")
    if args.key_action == "add":
        key = keystore.add_key(store, args.name)
        out = Path(args.out) if args.out else Path("collect_players") / args.name / keystore.PLAYER_FILE
        keystore.write_player_file(out, key)
        print(f"the key {key.name} is in {store}")
        print(f"give the player the file {out}; it goes next to the game program or in the data directory of the game")
        print("copy the key store to the collector again, or run the collector on this store")
        return 0
    if args.key_action == "revoke":
        keystore.revoke_key(store, args.name)
        print(f"the key {args.name} is revoked in {store}; the collector refuses it when it reads the store again")
        return 0
    if args.key_action == "limits":
        limits = {k: getattr(args, k) for k in keystore.LIMIT_NAMES if getattr(args, k) is not None}
        keystore.set_limits(store, args.name, limits)
        print(f"the key {args.name} has the limits {limits or 'of the collector (defaults)'}; copy the store to the collector again")
        return 0
    for name, entry in sorted(keystore.load_store(store).items()):
        state = "revoked" if entry.get("revoked") else "active"
        limits = keystore.key_limits(keystore.load_store(store), name)
        print(f"{name:24s} {state:8s} created {entry.get('created', '')}" + (f"  limits {limits}" if limits else ""))
    return 0


def _server_key(args: Any) -> int:
    from slcollect import wire

    path = Path(args.server_key)
    if args.server_key_action == "new":
        public = keystore.new_server_key(path)
        print(f"the private key of the collector is in {path}; it stays on the collector")
    else:
        public = wire.public_of(keystore.read_server_key(path))
    print(f"public key: {public.hex()}")
    return 0


def _serve(args: Any) -> int:
    from slcollect import wire
    from slcollect.server import make_server

    private = keystore.read_server_key(Path(args.server_key))
    # Each log line goes to the file at once (the collector runs with its output in collect.log).
    exempt = frozenset(args.exempt_address)
    server = make_server(
        Path(args.data), Path(args.keys), private, args.bind, args.port,
        log=lambda line: print(line, flush=True), exempt=exempt, replays=args.replays,
    )
    print(f"replays at one time: {args.replays} (in threads)", flush=True)
    if exempt:
        print(f"no limit of connections for each address for: {', '.join(sorted(exempt))} (a load test)", flush=True)
    print(f"public key of the collector: {wire.public_of(private).hex()}", flush=True)
    print(f"the collector listens on {args.bind}:{args.port}, data in {args.data}, keys in {args.keys}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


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


def _status(args: Any) -> int:
    index = Path(args.data) / "index.jsonl"
    rows = []
    if index.exists():
        rows = [json.loads(line) for line in index.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_key = Counter(r["key"] for r in rows)
    by_scenario = Counter(r["scenario"] for r in rows)
    verified = sum(1 for r in rows if r.get("verified"))
    print(f"{len(rows)} uploads kept, {verified} verified, {sum(r.get('human_commands', 0) for r in rows)} decisions of a person")
    for name, n in sorted(by_key.items()):
        print(f"  key {name:24s} {n}")
    for name, n in sorted(by_scenario.items()):
        print(f"  scenario {name:28s} {n}")
    return 0


def run(args: Any) -> int:
    return {"key": _key, "server-key": _server_key, "serve": _serve, "send": _send, "status": _status}[args.collect_command](args)


def add_parser(subparsers: Any) -> None:
    from slcollect.server import DEFAULT_PORT, REPLAYS

    p = subparsers.add_parser("collect", help="the collection of the games that people played, for the training")
    sub = p.add_subparsers(dest="collect_command", required=True)
    k = sub.add_parser("key", help="the keys of the players")
    k.add_argument("key_action", choices=("add", "revoke", "list", "limits"))
    k.add_argument("--rate", type=int, default=None, help="limits: uploads in 60 s (default 10)")
    k.add_argument("--concurrent", type=int, default=None, help="limits: uploads at one time (default 1)")
    k.add_argument("--quota-mb", dest="quota_mb", type=int, default=None, help="limits: MB a day (default 256)")
    k.add_argument("--unverified-mb", dest="unverified_mb", type=int, default=None, help="limits: MB a day that the replay refuses (default 32)")
    k.add_argument("name", nargs="?", default="")
    k.add_argument("--keys", default=DEFAULT_STORE, help="the key store")
    k.add_argument("--out", default=None, help="the player file (default collect_players/NAME/collect.key.txt)")
    sk = sub.add_parser("server-key", help="the key pair of the collector")
    sk.add_argument("server_key_action", choices=("new", "show"))
    sk.add_argument("--server-key", default=keystore.SERVER_FILE, help="the private key file of the collector")
    s = sub.add_parser("serve", help="run the collector")
    s.add_argument("--server-key", default=keystore.SERVER_FILE, help="the private key file of the collector")
    s.add_argument("--data", default="collected", help="the directory of the kept games")
    s.add_argument("--keys", default=DEFAULT_STORE)
    s.add_argument("--bind", default="0.0.0.0")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--replays", type=int, default=REPLAYS, help=f"replays at one time, in threads (default {REPLAYS})")
    s.add_argument("--exempt-address", action="append", default=[], help="an address with no limit of connections for each address and no block (a load test); repeat for more")
    u = sub.add_parser("send", help="send the saved games of this computer to the collector")
    u.add_argument("--url", default=None, help="the collector address, HOST:PORT (default: the address of the game)")
    u.add_argument("--key", default=None, help="the player key file")
    u.add_argument("--server-key", default=None, help="the public key of the collector, 64 hex digits (default: the key in the game)")
    u.add_argument("--save-dir", default=None, help="the save directory (default: the data directory of the game)")
    u.add_argument("--quiet", type=float, default=30.0, help="skip a file that changed in the last seconds")
    t = sub.add_parser("status", help="the counts of the kept games")
    t.add_argument("--data", default="collected")
    p.set_defaults(func=run)
