# The collector of played games: setup and operation

This runbook tells you how to set up and operate the collector (`slcollect`, `sl-cli collect`). The collector receives the save file of each played game, plays it again through the rules core, and keeps it. `docs/ARCHITECTURE.md` section 8.1 gives the causes of the design.

The collector has two modes:

- The service mode, for a collector on the Internet. It is a systemd service with a user of its own, a sandbox, limits, a restart after a stop, firewall limits, and daily backups (`tools/collect_service.sh`).
- The one-off mode, for development and tests. It is a process of the owner account, with no restart (`tools/collect_server.sh`).

The two modes use the same code and the same protocol.

## How the protection works

The collector speaks no HTTP. It is a TCP listener with no banner (owner, 2026-11-28). One connection carries one upload:

1. The game connects and sends one sealed packet. Then it closes its side of the connection (a half close).
2. The collector reads to the end of the packet and decrypts it with its private key. Then it does the checks and keeps the game.
3. The collector sends one sealed answer and closes the connection.

The collector closes the connection and sends no byte when the packet does not decrypt into a correct game upload. A web scanner, a port scanner, an SSH probe, a TLS hello, random bytes, and a packet for a different key get nothing. Thus a scanner finds no service, and the collector does not more than one decryption for scan traffic.

The collector has two kinds of keys.

1. The collector key pair (X25519). The private key stays on the collector. Each copy of the game has the public key. The game encrypts each packet with the public key, so only the private key can decrypt it.
2. One player key for each player (a shared secret for HMAC-SHA256). It shows which player sent a packet. You can revoke one player key and keep the others.

When a packet decrypts, the collector does these checks in sequence:

1. The authentication line is not more than 512 bytes. The bytes of the body have the form of a game upload. This check does not parse the body. If one of these checks is not satisfied, the collector drops the packet.
2. The time of the packet is not more than 600 s from the clock of the collector.
3. The player key is in the key store and is not revoked, and the HMAC is correct for that key. The HMAC covers the key name, the time, the nonce, and the SHA-256 of the body.
4. The nonce was not used before. The collector keeps the nonces of the last 20 minutes in a file, so a restart does not forget them.
5. The key sent not more than 10 packets in 60 s and not more than 256 MB in one day. One upload of the key is in progress at most.
6. The collector parses the body and does a check of the bounds of each part (see "The bounds of a game").
7. The collector replays the game. Each recorded hash must agree. A game that does not agree goes to `unverified/`, not more than 32 MB a day for each key.

The answer is encrypted with the session key of that packet, so only the sender can read it. It has a status number (the HTTP codes: 200, 401, 409, 422, 429, 503, 507) and a message.

A sender with the public key and a body of the correct form gets an encrypted refusal if check 2, 3, or 4 is not satisfied. A player with a revoked key must see why the game does not send. An unknown key name and an incorrect HMAC give the same message, so a sender cannot find the names of the keys.

The packet on the wire:

- An ephemeral X25519 public key (32 bytes), a nonce (12 bytes), and the ChaCha20-Poly1305 ciphertext.
- The encryption key is HKDF-SHA256 of the X25519 shared secret, with the two public keys in the HKDF information.
- The plaintext is one JSON line (player key name, time, nonce, HMAC), a newline, and the upload body.

`src/slcollect/wire.py` has the full description.

## The bounds of a game

The collector refuses each part of a packet that is out of these bounds. The values are some times larger than the largest part of 164 real save files. The largest real header is 279 bytes, and the largest real command line is 242 bytes with 3 levels.

| Part | Bound |
|---|---|
| Packet | more than 60 bytes, not more than 4 MB plus 572 bytes. The packet must come in 60 s, with no pause of 10 s |
| Authentication line | not more than 512 bytes. A key name of 1 to 64 of `a-z 0-9 - _ .`, a time of digits, a nonce of 32 hex digits, an HMAC of 64 hex digits |
| Body | not more than 4 MB. Valid UTF-8 JSON, with no NaN, no Infinity, no very long integer |
| Game | 1 header and 1 to 20,000 command lines |
| Header | not more than 24 fields. A field name of `a-z 0-9 _`, not more than 32 characters. Each value is a short text (200 characters), an integer (10^9), a boolean, or a list of 64 of these at most. An object of 16 of these is also permitted |
| Header values | a game_id of 1 to 160 of `A-Z a-z 0-9 _ . -`, a known scenario, a seed of 0 to 2^63-1, switches of not more than 32 short texts. The board is always the board of the scenario |
| Command line | only the fields `command_id`, `hash`, `payload`, `player`, and `source`. A hash of 64 hex digits, a command_id of 16 hex digits, a player of 0 or 1, a source of not more than 32 of `a-z _` |
| Payload | not more than 16 fields with names of `a-z 0-9 _`. Each value is a short text (200 characters), an integer (10^9), or a list of 64 of these at most |
| Answer | the game reads not more than 64 kB |

## The files

| File | Service mode | One-off mode | What it is |
|---|---|---|---|
| The private key | `/var/lib/slcollect/keys/collector_server.key.txt` | `~/squad_leader_collect/collector_server.key.txt` | one line `sl-collect-server <hex>`, mode 600. Only the collector can read it |
| The key store | `/var/lib/slcollect/keys/collect_keys.key.txt` | `~/squad_leader_collect/collect_keys.key.txt` | the secret of each player key, mode 600 |
| The games | `/var/lib/slcollect/data/` | `~/squad_leader_collect_data/` | `games/`, `unverified/`, `index.jsonl`, `nonces.txt` |
| The guard | `/var/lib/slcollect/data/` | `~/squad_leader_collect_data/` | `security.jsonl` (each security event), `blocks.json` (the blocked addresses and the suspended keys) |
| The log | `journalctl -u slcollect` | `~/squad_leader_collect/collect.log` | each upload, and the drops (20 lines a minute, then a count) |
| The backups | `/var/backups/slcollect/` | none | a daily copy of the keys and the games, 14 are kept, root only |

Other files:

- `DEFAULT_COLLECTOR_PUBLIC_KEY` and `DEFAULT_COLLECTOR` in `src/slcollect/settings.py`: the public key and the address of the tars collector. They are not secrets.
- `collector.json` next to the program in a package: the address of the collector and, as an option, its public key.
- The key store of the owner is `collect_keys.key.txt` at the top of the project. The player files are `<name>.key.txt` or `collect.key.txt`.

Git does not record a file if its name ends in `.key.txt`. Do not put a private key or a player key in a log, a ticket, a message, or a package. `tools/package.py` stops the build if a key file is in the package folder.

The index keeps a keyed hash of the network address of each upload (`address_hash`), not the address. The collector makes the hash key from its private key, so one address always gives the same hash.

The game finds the public key of the collector in this sequence. The first one that it finds is the key that it uses:

1. The environment variable `SL_COLLECTOR_KEY` (64 hex digits).
2. `"public_key"` in `collector.json` next to the program (a package only).
3. `DEFAULT_COLLECTOR_PUBLIC_KEY` in `src/slcollect/settings.py`.

The game finds the address of the collector in almost the same sequence: `SL_COLLECTOR`, the settings of the player, `collector.json`, and then `DEFAULT_COLLECTOR`. An address is `HOST:PORT` or `HOST` (port 5170). The game also reads the older form `http://HOST:PORT/`. `play.sh` and `resume.sh` give the address with `--url`.

## The collector on tars at this time

- Address: `172.20.1.175:5170` (`tars.uberadmin.com`).
- Public key: `d0dc447fce0113202374b8bc30f0124b01dcba0507f75678bcb9282823ec9973`.
- Mode: one-off, in `~/squad_leader_collect` with data in `~/squad_leader_collect_data`. The service mode is prepared. Do "Install the service" to move to it.

## Install the service

Do these steps on the collector host, for a collector on the Internet. The host must be Linux with systemd, nftables, Python 3.12 or a subsequent version, and `python3-venv`. You must have sudo.

1. Make a minimum of one player key on the workstation. The install needs the key store:

   ```
   sl-cli collect key add <name>
   ```

2. Copy the code to the collector host:

   ```
   python tools/collect_deploy.py HOST        # from the workstation, with ssh
   python tools/collect_deploy.py --local     # on the collector host itself
   ```

   The deploy copies the code, the key store, and the scripts to `~/squad_leader_collect` (the staged copy). If the service is not installed, it also starts the one-off collector.

3. Install the service:

   ```
   sudo bash ~/squad_leader_collect/tools/collect_service.sh install
   ```

   The script does these steps:

   - It makes the system user `slcollect` with no login and no sudo.
   - It installs the code in `/opt/slcollect/venv` (owner root) with the versions of `constraints.txt`.
   - It makes `/var/lib/slcollect/keys` (mode 700) and `/var/lib/slcollect/data` (mode 750, group `slcollect`).
   - It moves the one-off collector to the service: it copies the key pair, the key store, and the games, so the public key does not change. Then it stops the one-off process.
   - It adds your account to the group `slcollect`, so you can read the games after your next login. You cannot read the keys.
   - It installs `slcollect.service` and `slcollect-backup.timer`, lets port 5170 in through ufw, and starts the service.
   - It makes the first backup copy. Then it deletes the staged copy of the private key, so the private key is not in your home directory.
   - It writes the public key to its output. If the collector had no key pair, the script makes one. Give that public key to the games (step 4).

4. Give the public key to the games that send to this collector, if it is a new key pair. Use one of these methods:

   - For the default collector of the project: put the key in `DEFAULT_COLLECTOR_PUBLIC_KEY` in `src/slcollect/settings.py`. Change `DEFAULT_COLLECTOR` too if the address changes.
   - For a package that sends to a different collector: give the address and the key to the packager. The packager writes the two values to `collector.json`:

     ```
     python tools/package.py --collector HOST:5170 --collector-key 0123...cdef
     ```

   - For one run from the source tree: set `SL_COLLECTOR_KEY=0123...cdef`, or give `sl-cli collect send --server-key 0123...cdef`.

5. Do a test of the setup (see "Make sure that the collector works").

6. Copy one backup file from `/var/backups/slcollect/` to a different computer. A backup on the same host does not help if the host is lost.

7. On the router, forward TCP port 5170 to the collector host when you accept players from the Internet.

### What the service has

| Item | Value |
|---|---|
| User | `slcollect`, a system user with no shell |
| Restart | `Restart=always`, after 5 s |
| Limits | 2 GB of memory, 256 tasks, 1,024 open files, 2 processor cores |
| Sandbox | A read-only system with no home directories, and a private `/tmp` and devices. No new privileges and no capabilities. Only the system calls of a usual service, and only IPv4, IPv6, and Unix sockets. It can write only in `/var/lib/slcollect` |
| Firewall | the table `inet slcollect` (`tools/collect_service/slcollect.nft`): not more than 8 open connections and 30 new connections a minute from one address. The service loads it at its start and deletes it at its stop |
| Backups | each day, `/var/backups/slcollect/slcollect-<time>.tar.gz` with the keys and the games, mode 600. 14 are kept |
| Log | the journal of systemd, which deletes expired lines automatically |

### Operate the service

| Task | Command |
|---|---|
| State, public key, and last log lines | `sudo bash ~/squad_leader_collect/tools/collect_service.sh status` |
| New code | `python tools/collect_deploy.py --local`, and then `sudo bash ~/squad_leader_collect/tools/collect_service.sh update` |
| New key store | `python tools/collect_deploy.py --keys-only --local`, then `sudo bash ~/squad_leader_collect/tools/collect_service.sh keys` |
| One backup immediately | `sudo bash ~/squad_leader_collect/tools/collect_service.sh backup` |
| Stop or start | `sudo systemctl stop slcollect` or `sudo systemctl start slcollect` |
| Look at the log | `journalctl -u slcollect -f` |
| Counts of the kept games | `/opt/slcollect/venv/bin/sl-cli collect status --data /var/lib/slcollect/data` |
| Remove the service | `sudo bash ~/squad_leader_collect/tools/collect_service.sh uninstall` (the keys, the games, and the backups stay) |

For a different host, use `python tools/collect_deploy.py HOST` in place of `--local`, and run the `sudo` command on that host.

## The one-off mode

The one-off mode is for development and tests on tars. It runs as the owner account, with no sandbox and no restart.

| Task | Command |
|---|---|
| Install the code and start, or restart | `python tools/collect_deploy.py --local` |
| Restart with the code that is there | `bash ~/squad_leader_collect/tools/collect_server.sh` |
| Stop | `kill -TERM -- -$(cat ~/squad_leader_collect/collect.pid)` |
| Look at the log | `tail -f ~/squad_leader_collect/collect.log` |
| Counts of the kept games | `cd ~/squad_leader_collect && venv/bin/sl-cli collect status --data ~/squad_leader_collect_data` |

`tools/collect_server.sh` makes the key pair at the first start. It does not start when the service is installed, so the two modes do not use the port at the same time.

## Make the key pair by hand

The install script and `tools/collect_server.sh` make the key pair when it is missing. To make one by hand:

```
sl-cli collect server-key new --server-key collector_server.key.txt
```

The command writes the private key with mode 600 and writes the public key to its output. It does not replace a file that exists. Thus you cannot replace a key pair by accident. `sl-cli collect server-key show --server-key FILE` gives the public key of a key file.

To start a collector by hand:

```
sl-cli collect serve --data DIR --keys collect_keys.key.txt --server-key collector_server.key.txt --bind 0.0.0.0 --port 5170
```

## Player keys

1. Make a key on the workstation:

   ```
   sl-cli collect key add <name> --out <name>.key.txt
   ```

   A key name has 1 to 64 of the characters `a-z 0-9 - _ .`.

2. Copy the key store to the collector. The collector reads the store again when the file changes, so a restart is not necessary:

   ```
   python tools/collect_deploy.py --keys-only --local      # or HOST in place of --local
   sudo bash ~/squad_leader_collect/tools/collect_service.sh keys    # the service mode only
   ```

3. Give the player file to the player. For a package, it goes next to the program or in the data directory of the player as `collect.key.txt`. From the source tree, `play.sh` reads `rondilley.key.txt`.

To stop one key, revoke it and copy the store again (steps 2 and 3 above, with `sl-cli collect key revoke <name>` first). The index keeps the name of a revoked key, so you can find and remove its games. `sl-cli collect key list` gives each key and its state.

## Test games and the test key

The key `motivator` (`motivator.key.txt`) is for the functional tests. Its games stay apart from the games of the owner, on the computer and on the collector:

```
./play.sh --test                     # a test game, the test key, the test data directory
./play.sh --test --agents v1,v2      # computer against computer
```

The test data directory is `~/.local/share/squad-leader-expeditionem-test`. Never send a test game with `rondilley.key.txt`.

## Load tests: the limits of the test key

The limits of one key and of one address stop a load test from one computer. Two settings change them for a test only:

- A key can have its own limits in the key store. A key with no limits of its own has the defaults: 10 packets a minute, 1 upload at a time, 256 MB a day, and 32 MB a day that the replay check refuses. Give other limits only to the test key:

  ```
  sl-cli collect key limits motivator --rate 1000 --concurrent 100 --quota-mb 4096 --unverified-mb 512
  sl-cli collect key limits motivator          # no values: the defaults again
  python tools/collect_deploy.py --keys-only --local
  ```

- `--exempt-address ADDRESS` on `sl-cli collect serve` takes one address out of the limit of 4 connections for each address. Give it only the address of the test computer. Start the one-off collector with it:

  ```
  bash ~/squad_leader_collect/tools/collect_server.sh --exempt-address 172.20.1.175
  ```

  A start with no argument (or `python tools/collect_deploy.py --local`) removes the exemption.

The test key at this time has the limits of the first line, and the one-off collector on tars has the exemption for `172.20.1.175`.

The load test of 2026-11-28: 100 games of two computers at the same time, and all 100 sent at the same moment with the test key.

- All 100 went on the first try. Each one is on the collector, with the key `motivator`, with its replay check correct and its file the same as the local save.
- The collector kept the 100 games (66,392 commands) in 61 s. This is approximately 100 games a minute, or 1,100 commands a second.
- The time from the send to the answer was 7 s at minimum, 43 s at the median, and 68 s at maximum. The collector used 167 MB of memory.
- The replay was the limit. The replays ran in threads of one Python process, so they used approximately one processor core.

After this test, the replays ran for a short time in a pool of processes. The load test of 2026-11-28 with 200 games and 16 replay processes:

- All 200 went on the first try, each with its replay check correct and its file the same as the local save.
- The collector kept the 200 games (134,388 commands) in 9 s. The time from the send to the answer was 0.7 s at minimum, 5.1 s at the median, and 9.1 s at maximum. The collector and its replay processes used 1.9 GB of memory.

Then the owner told the project to run the replays in the threads of the collector, 5 at one time (`--replays`, default 5). The load test of 2026-11-28 with 200 new games (133,979 commands):

- All 200 went on the first try, and the replay check of each one was correct.
- The collector kept the 200 games in 52 s. The time from the send to the answer was 6.6 s at minimum, 26 s at the median, and 52 s at maximum. The collector used 296 MB of memory and 17 threads.
- The Python of tars has the global interpreter lock. Thus the 5 replays share one processor core, approximately 2,600 commands a second. A packet waits 60 s for a replay slot at most, so a larger number of uploads at the same time can get "the collector is busy". Then the client sends the game again.

Do a load test in two steps, each with a memory limit. A test that runs each game in its own process, and then sends from a second process, uses approximately 120 MB to 1.4 GB for each process. On 2026-11-28, 200 such games at the same time used all of the 62 GB of tars, and the kernel stopped processes.

1. Play the games with a limit on the number at the same time, for example 12 at a time with `xargs -P 12`, in `systemd-run --user --scope -p MemoryMax=24G`. Each game goes to its own data directory.
2. Send all of the games from one process, one thread for each game, which start at one barrier. The collector sees the same number of connections at the same time.

## Make sure that the collector works

The collector has no ping, and it gives no answer to a packet that does not decrypt. A connection that sends text gets no byte, and this result is correct. To do a test of the collector, send a game with a key:

```
SL_DATA_DIR=~/.local/share/squad-leader-expeditionem-test \
  venv/bin/sl-cli collect send --url 172.20.1.175:5170 --key motivator.key.txt \
  --save-dir ~/.local/share/squad-leader-expeditionem-test/games --quiet 0
```

Then examine the results:

- The output of the send gives `1 games sent`, or `1 the collector had` for a game that it sent before.
- The last line of `index.jsonl` in the data directory has the game, the key, and `"verified": true`.
- The log has a line `upload <game> from <key>: ... verified`.

## Replace the key pair

A new key pair stops each game that has the previous public key. Those games cannot send until they get the new public key. The games stay on the computers of the players and go at the next send that works. Replace the key pair only when the private key is lost or a different person has a copy of it.

1. On the collector, move the previous private key away and make a new one. For the service mode:

   ```
   sudo systemctl stop slcollect
   sudo mv /var/lib/slcollect/keys/collector_server.key.txt /var/lib/slcollect/keys/retired.key.txt
   sudo -u slcollect /opt/slcollect/venv/bin/sl-cli collect server-key new --server-key /var/lib/slcollect/keys/collector_server.key.txt
   sudo systemctl start slcollect
   ```

2. Put the new public key in each place from step 4 of "Install the service": `DEFAULT_COLLECTOR_PUBLIC_KEY`, `collector.json` of each package, and `SL_COLLECTOR_KEY`.
3. Build and send a new package to the players.
4. Do the test in "Make sure that the collector works".
5. Delete the retired key file when it is not necessary.

A person with a copy of the private key can read the packets that they captured on the network. They cannot send a game without a player key. If a different person also has a player key, revoke it.

## The security review of 2026-11-28

A reviewer did tests of the collector against a local copy. Each finding has a fix in the code, and `tests/collect/test_collect.py` has a test for each fix.

| Attack | Protection |
|---|---|
| A request parser on the Internet | No HTTP. The collector reads bytes to the half close and decrypts them. Nothing parses data before the decryption. |
| Many connections, or connections that send one byte at a time | asyncio holds the connections, so a slow connection costs no thread. Not more than 256 connections in total and 4 from one address. The packet must come in 60 s with no pause of 10 s. In the service mode, the firewall also limits each address. |
| Large packets to use the memory | A packet is not more than 4 MB plus 572 bytes. The collector stops the read at that length and drops the connection. |
| A body that makes a large parse (has the public key) | A check of the bytes before the player key. The parse occurs only after the player key, in one of 5 replay slots. |
| A deep JSON nest, a very long integer, NaN, data out of bounds | The parser and the bound checks refuse each one (see "The bounds of a game"). |
| A file path in the header of a game (has a player key) | The collector ignores the board name of the header and uses the board of the scenario. |
| Many long games to use the processor (has a player key) | 10 packets a minute and one upload at a time for each key. Not more than 20,000 commands in a game. A wait of 60 s for a replay slot at most. |
| Full disk (has a player key) | 256 MB a day for each key, and 32 MB a day of games that the replay check refuses. No upload when the disk has less than 1 GB free. |
| A game_id of a different player | One game_id belongs to the key that sent it first. |
| A captured packet sent again | The nonces of the last 20 minutes are in `nonces.txt`, and they stay after a restart. |
| The names of the player keys | An unknown key name and an incorrect HMAC give the same message. |
| Log flood and false log lines | 20 drop lines a minute, then one count. No control character goes into the log. |
| A broken key store | The collector keeps the last keys that it read. |
| A process that an attacker controls | The service user has no access to the project, the keys of the owner, or the home directories, and the sandbox limits the system calls. |
| A crash | systemd starts the service again after 5 s. |
| Lost keys or games | A daily backup. Copy one to a different computer. |
| A new release of a dependency at deploy time | The install uses the versions of `constraints.txt`. |

The live collector on tars (one-off mode) gave these results:

- 40 connections that each sent almost 4 MB from one address: the collector refused 37 immediately. Its memory increased by less than 4 MB.
- A connection that sent one byte each 5 s: closed after 60 s with no byte.
- A connection that sent an HTTP request and waited: closed after 10 s with no byte.
- HTTP, TLS, and SSH probes: 0 bytes back.
- A test game sent with `motivator.key.txt`: the collector kept it, and its replay check gave no error.

These risks stay:

- An open TCP port answers the TCP handshake, so a scanner can see that port 5170 is open. It gets no byte from the collector. Only a firewall rule that admits only some networks can hide the port.
- A player with a key can send games that are not correct, up to the quotas. Revoke the key, and remove its games with the index.

## The guard: protection against probes and fuzzing

The collector does not trust a byte of an upload (owner, 2026-11-28). Each step refuses a bad packet: the seal, the authentication line, the player key, the form of the body, the bounds of each part, and the replay. The guard (`src/slcollect/guard.py`) counts the refusals and does the actions below.

| Sign | Who gets it | Points or strikes |
|---|---|---|
| A packet dropped before the player key: a probe, random bytes, a seal to a different key, a changed byte, too slow, too long, the connection limit | the address | 1 point |
| A time that is not near the time of the collector | the address | 1 point |
| An unknown key or an incorrect MAC | the address | 2 points |
| A nonce that comes a second time (a captured packet) | the address | 5 points |
| An upload with a good MAC that the game client cannot make (the list below the table) | the key, and the address | 1 strike, and 5 points |

The uploads that the game client cannot make:

- A body in a different form, or a part out of the bounds.
- A game_id that is not valid, or the game_id of a different key.
- A game that is not a save file.

The actions:

- At 20 points in 10 minutes, the collector blocks the address. It closes each new connection from that address with no byte. The block is 15 minutes the first time, then 1 hour, 4 hours, and 24 hours. The level goes back to zero after 7 days with no block.
- At 3 strikes in one day, the collector suspends the key for 1 day, then 3 days, then 7 days. The answer to a suspended key is 401, so the client stops. A key is real, so a strike is a strong sign: the key was stolen, or a person changed the client.
- An IPv6 address counts as its /64 network. An exempt address (`--exempt-address`) gets points and events, and no block.
- Each block, each suspension, and each strike puts a line that starts with `ALERT` in the log.

Other controls:

- The body must be the exact bytes that `wire.encode_upload` writes for its parsed data. The collector refuses a key two times in an object, a space, a different order, or an escape that the client does not write. Thus the file that the collector keeps has the same bytes as the body that it examined.
- The authentication line has only the fields `key`, `time`, `nonce`, and `mac`, and it must have all four.
- A game_id starts with a letter or a digit. A package version has letters, digits, and `.+_-` only.
- A replay stops after 60 s of processor time (`verify.REPLAY_CPU_SECONDS`). A game made to find a slow path of the rules thus cannot hold a replay slot. This gives an event and no strike, because a real game can be long.
- All of the packets in memory are 256 MB at most (`MAX_BUFFERED_BYTES`).
- `security.jsonl` gets 600 events a minute at most, then one count. It goes to `security.jsonl.1` at 50 MB. The memory of the counts has a limit of 100,000 addresses and keys.

Examine the guard:

```
grep ALERT ~/squad_leader_collect/collect.log
tail -n 20 ~/squad_leader_collect_data/security.jsonl
cat ~/squad_leader_collect_data/blocks.json
```

To remove a block or a suspension, stop the collector, remove the entry from `blocks.json`, and start the collector.

The tests (`tests/collect/test_guard.py`) send 400 changed sealed packets and 870 changed bodies from a real key. Each one must get a known refusal or go to the correct folder, with no status 500 and no exception. Each game in `games/` must also pass a new replay. A run of 12,000 more changed bodies with other seeds gave no defect.

## Error messages

| Message | Cause | Action |
|---|---|---|
| `dropped the request: its public key is not the key that this game has` | The game has a different public key from the collector. | Compare `sl-cli collect server-key show` on the collector with the key of the game. Correct the key of the game. |
| `the collector at ADDRESS did not answer` | The collector does not run, the address is not correct, or a firewall stops the connection. | Start the collector. Make sure of the address and the firewall. |
| `the collector address is not valid` | The address is not `HOST:PORT`. | Correct the address. |
| `the collector refused the key` | The player key is not in the store, is revoked, or the store on the collector is not current. | Copy the store again, or make a new player key. |
| `more than 10 uploads in 60 s`, `more than 256 MB in one day`, or `of games that are not verified` | The limits of one key. | The game sends the remaining games at the next start. |
| `the collector is busy` or `the collector has no space` | No replay slot in 60 s, or less than 1 GB free on the collector. | The game sends again at the next start. For no space, make space on the collector. |
| `the time of the request is not near the time of the collector` | The clock of the player or of the collector has an error of more than 600 s. | Correct the clock (NTP). |
| `cannot read the collector key` when the collector starts | The private key file is missing or damaged. | Put the backup copy back. If there is no backup, replace the key pair. |
| `the nftables rules of slcollect.nft do not load` | The install script found an error in the firewall rules. | Read the error of `nft -c -f /opt/slcollect/slcollect.nft`. |
| `dropped: ...` in the log | A packet that did not decrypt. Usually this is scan traffic. | No action is necessary. |
