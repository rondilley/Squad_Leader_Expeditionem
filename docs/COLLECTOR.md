# The collector of played games: setup and operation

This runbook tells you how to set up and operate the collector. The collector receives the save file of each played game and keeps it. `docs/ARCHITECTURE.md` section 8.1 gives the causes of the design.

The collector and the key issuer are one C executable, `slcollect` (the directory `collector/`). It uses only the base system of OpenBSD: cc, make, libc, and libcrypto of LibreSSL. The collector host has no Python (owner, 2026-12-09). `slcollect` has these commands:

| Command | What it does |
|---|---|
| `slcollect serve` | The TCP listener of the uploads, port 5170 |
| `slcollect issuer` | It reads the key requests of the website and sends a player key by mail |
| `slcollect key add, revoke, list, limits` | The keys of the players |
| `slcollect server-key new, show` | The key pair of the collector |
| `slcollect status DIR` | The counts of the kept games |
| `slcollect version` | The version |

It runs on an OpenBSD host as two rc.d(8) daemons, `slcollect` and `slissuer`, with a user of its own, limits, pf rules, and daily backups (`tools/collect_service.sh`). The collector starts as root, and then it does `chroot(2)` to `/var/slcollect` and becomes the user `_slcollect` before it reads a byte from the network. It runs in `pledge(2)` and `unveil(2)`, and it writes each event to syslog (refer to "The log of the collector").

The rules core is Python, so the collector does not play a game again. The workstation does it on a copy of the data (`sl-cli collect verify`, refer to "Check the kept games").

## How the protection works

The collector speaks no HTTP and sends no control message. It is a TCP listener with no banner (owner, 2026-11-28 and 2026-12-09). One connection carries one upload:

1. The game connects and sends one sealed packet. Then it closes its side of the connection (a half close).
2. The collector reads to the end of the packet and decrypts it with its private key. Then it does the checks and keeps the game.
3. The collector sends one sealed answer and closes the connection.

The collector answers only an accepted upload. The answer is one sealed object: `{"accepted": true, "game_id": "...", "stored": true}`. "stored" is false when the collector has the same game. For each other packet, the collector closes the connection and sends no byte. These packets get nothing:

- A web scanner, a port scanner, an SSH probe, a TLS hello, and random bytes.
- A packet for a different key pair.
- A packet with a player key that is not known, is revoked, or is suspended.
- A packet with an incorrect HMAC, a time that is not near the clock of the collector, or a nonce that was used before.
- A body that is not in the form of the game client, or a part out of its bounds.
- A key above its limits, and an upload when the disk of the collector is almost full.

The cause goes to the log of the collector only. Thus a sender gets no information about the keys or the checks. The game cannot know the cause, so it keeps the game and tries again at the next send. After 3 games in a row with no answer, it stops for that send (`slcollect.client.MAX_DROPS`).

The collector has two kinds of keys.

1. The collector key pair (X25519). The private key stays on the collector. Each copy of the game has the public key. The game encrypts each packet with the public key, so only the private key can decrypt it.
2. One player key for each player (a shared secret for HMAC-SHA256). It shows which player sent a packet. You can revoke one player key and keep the others.

When a packet decrypts, the collector does these checks in sequence:

1. The authentication line has the full form that the game writes, with a key, a time, a nonce, and a MAC. The bytes of the body start as a game upload. This check does not parse the body.
2. The time of the packet is not more than 600 s from the clock of the collector.
3. The player key is in the key store and is not revoked, and the HMAC is correct for that key. The HMAC covers the key name, the time, the nonce, and the SHA-256 of the body.
4. The guard did not stop the key (refer to "The guard").
5. The nonce was not used before. The collector keeps the nonces of the last 20 minutes in a file, so a restart does not forget them.
6. The key sent not more than 10 packets in 60 s and not more than 256 MB in one day.
7. The body is in the exact form of the game client, and each part is in its bounds (`collector/canon.c`, refer to "The bounds of a game").
8. The game_id belongs to this key, and a game that the collector has from a previous upload is not longer than the new game.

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
| Body | not more than 4 MB. The exact bytes that `wire.encode_upload` writes: the keys of each object in order, no space, only the escapes of the client, no float, no leading zero |
| Game | 1 header and 1 to 20,000 command lines |
| Header | not more than 24 fields. A field name of `a-z 0-9 _`, not more than 32 characters. Each value is a short text (200 characters), an integer (10^9), a boolean, or a list of 64 of these at most. An object of 16 of these is also permitted |
| game_id | 1 to 160 of `A-Z a-z 0-9 _ . -`, and the first character is a letter or a digit |
| Command line | only the fields `command_id`, `hash`, `payload`, `player`, and `source`, in that order. A hash and a payload are necessary |
| Payload | not more than 16 fields with names of `a-z 0-9 _`. Each value is a short text (200 characters), an integer (10^9), or a list of 64 of these at most |
| Package version | 1 to 64 of `A-Z a-z 0-9 . + _ -` |
| Answer | the game reads not more than 64 kB |

The replay on the workstation examines the scenario name, the seed, and the switches.

## The files

| File | Path | What it is |
|---|---|---|
| The program | `/usr/local/sbin/slcollect` | owner root, mode 555 |
| The private key | `/var/slcollect/keys/collector_server.key.txt` | one line `sl-collect-server <hex>`, mode 600. Only the collector can read it |
| The key store | `/var/slcollect/keys/collect_keys.key.txt` | a text file, mode 600: the first line is `sl-collect-keys 2`, then one line for each key (name, secret, created, revoked, rate, quota, e-mail, player name) |
| The games | `/var/slcollect/data/incoming/` | one file `<game_id>.jsonl` for each game, the save file lines |
| The index | `/var/slcollect/data/index.jsonl` | one line for each kept upload: the address hash, the size, the game_id, the key, the lines, the package, and the time |
| The nonces | `/var/slcollect/data/nonces.txt` | the nonces of the last 20 minutes |
| The guard | `/var/slcollect/data/security.jsonl`, `blocks.txt` | each security event, and the blocked addresses and the suspended keys |
| The log | `/var/log/daemon`, tag `slcollect` | each upload, each refusal, and the drops (20 lines a minute, then a count) |
| The backups | `/var/backups/slcollect/` | a daily copy of the keys, the games, and the issuer state, 14 are kept, root only |
| The log of the key requests | `/var/www/logs/keyrequests.log` | one line of httpd(8) for each request of the key form. Owner root, group `_slcollect`, mode 640 |
| The queue of the issuer | `/var/slcollect/issuer/queue/` | one `.req` file for each request that the issuer read from the log |
| The issuer state | `/var/slcollect/issuer/state.txt` | the position in the log, and the times of the recent mails and requests by keyed hash. No e-mail address |
| The `failed/` directory | `/var/slcollect/issuer/failed/` | the requests that the mail system refused. The issuer deletes them after 30 days |
| The issuer log | `/var/log/daemon`, tag `slissuer` | each request: the key name and the result. No e-mail address |

Other files:

- `DEFAULT_COLLECTOR_PUBLIC_KEY` and `DEFAULT_COLLECTOR` in `src/slcollect/settings.py`: the public key and the address of the collector. They are not secrets.
- `collector.json` next to the program in a package: the address of the collector and, as an option, its public key.
- The player file of the game is `collect.key.txt` in the data directory of the player. The launcher writes it from the key line.

Git does not record a file if its name ends in `.key.txt`. Do not put a private key or a player key in a log, a ticket, a message, or a package. `tools/package.py` stops the build if a key file is in the package folder.

The index keeps a keyed hash of the network address of each upload (`address_hash`), not the address. The collector makes the hash key from its private key, so one address always gives the same hash.

The game finds the public key of the collector in this sequence. The first one that it finds is the key that it uses:

1. The environment variable `SL_COLLECTOR_KEY` (64 hex digits).
2. `"public_key"` in `collector.json` next to the program (a package only).
3. `DEFAULT_COLLECTOR_PUBLIC_KEY` in `src/slcollect/settings.py`.

The game finds the address of the collector in almost the same sequence: `SL_COLLECTOR`, the settings of the player, `collector.json`, and then `DEFAULT_COLLECTOR`. An address is `HOST:PORT` or `HOST` (port 5170).

## Install the service

There are two methods. Both use the same install script, `tools/collect_service.sh`:

- A binary package. A build host compiles the executable, and the target host only installs it. Use this method for an Internet host that must not compile, or that has no compiler (refer to "Make a binary package").
- The staged sources. The target host compiles the executable with cc and make. Use this method for a host where you can compile.

Do these steps on an OpenBSD host. You must have doas. No package of the ports is necessary.

1. On the host, start the mail system:

   ```
   doas rcctl enable smtpd && doas rcctl start smtpd
   ```

2. Put the collector on the host. Use one of these methods:

   - A binary package: make it (refer to "Make a binary package"), copy the `.tgz` file to the host, and extract it with `tar -xzf`.
   - The staged sources: `python tools/collect_deploy.py USER@HOST` on the workstation. The deploy copies `collector/`, the service files, and this runbook to `~/squad_leader_collect`.

   Neither method copies a key.

3. Install the services. Use the script of the package or of the staged copy:

   ```
   doas sh slcollect-VERSION-openbsd-RELEASE-MACHINE/tools/collect_service.sh install
   doas sh ~/squad_leader_collect/tools/collect_service.sh install
   ```

   The script does these steps:

   - With a binary package, it compares the OpenBSD release and the machine of the package with the host, and stops if they are different. It examines the checksums in `SHA256`, and runs the test program of the package. If a check fails, it stops.
   - With the staged sources, it builds `slcollect` and its test program in a temporary directory and runs the tests. If a test fails, it stops.
   - It installs the program in `/usr/local/sbin/slcollect`.
   - It makes the system user `_slcollect` with no login.
   - It makes `/var/slcollect/keys` (mode 700), `/var/slcollect/data` (mode 750, group `_slcollect`), and `/var/slcollect/issuer` (mode 700).
   - It installs `/etc/rc.d/slcollect` and `/etc/rc.d/slissuer`, their login classes in `/etc/login.conf.d/`, and the pf anchor `/etc/pf.slcollect.conf`.
   - It makes `/var/www/logs/keyrequests.log` (owner root, group `_slcollect`, mode 640), and adds its line to `/etc/newsyslog.conf`.
   - It makes a new key pair if there is no private key, and writes the public key to its output. Give that public key to the games (step 5).
   - It adds the daily backup to `/etc/daily.local`.
   - It adds your account to the group `_slcollect`, so you can read the games after your next login. You cannot read the keys.
   - It starts the two services and makes the first backup copy.

4. Add the anchor of the collector to `/etc/pf.conf`, near its end, if the install gave a warning about it. Then load the rules:

   ```
   anchor "slcollect"
   load anchor "slcollect" from "/etc/pf.slcollect.conf"
   ```

   ```
   doas pfctl -f /etc/pf.conf
   ```

   The primary rules of `/etc/pf.conf` must also let TCP port 5170 in.

5. Give the public key to the games that send to this collector. Use one of these methods:

   - For the default collector of the project: put the key in `DEFAULT_COLLECTOR_PUBLIC_KEY` in `src/slcollect/settings.py`. Change `DEFAULT_COLLECTOR` too if the address changes. Change the two values together.
   - For a package that sends to a different collector: give the address and the key to the packager. The packager writes the two values to `collector.json`:

     ```
     python tools/package.py --collector HOST:5170 --collector-key 0123...cdef
     ```

   - For one run from the source tree: set `SL_COLLECTOR_KEY=0123...cdef`, or give `sl-cli collect send --server-key 0123...cdef`.

6. Make a player key and do a test of the setup (refer to "Player keys" and "Make sure that the collector works").

7. Copy one backup file from `/var/backups/slcollect/` to a different computer. A backup on the same host does not help if the host is lost.

### What the services have

| Item | Value |
|---|---|
| User | `_slcollect`, a system user with no shell, for the two services |
| Privileges of the collector | rc.d starts it as root. As root it reads the server key (owner root, mode 600), opens port 5170, opens syslog, and sets its limits. Then it does `chroot(2)` to `/var/slcollect`, changes to the user and the group `_slcollect` (real, effective, and saved IDs), and makes sure that it cannot become root again. Then it goes into the background. Each directory to `/var/slcollect` must be of root and not writable by a group or other users. If not, the collector does not start |
| Start | `rcctl` starts the two services at each boot. rc.d does not start a service again after a crash: `collect_service.sh status` shows a stopped service |
| Sandbox | `slcollect serve`: in the chroot, unveil of `/data` (read and write) and the key store (read), then pledge `stdio rpath wpath cpath inet`. No core file (`RLIMIT_CORE` 0), a limit of open files, and umask 027. `slcollect issuer`: pledge `stdio rpath wpath cpath flock proc exec`, unveil of the log directory, the queue, the state, the key store, and `/usr/sbin/sendmail` |
| Limits | the login class `slcollect`: 512 MB of data, 1,024 open files. The login class `slissuer`: 128 MB, 256 open files, 32 processes |
| pf | the anchor `slcollect`: not more than 8 open connections and 30 new connections a minute from one address to port 5170. The user `_slcollect` makes no connection out |
| Backups | each day (`/etc/daily.local`), `/var/backups/slcollect/slcollect-<time>.tar.gz` with the keys, the games, and the issuer state, mode 600. 14 are kept |
| Log | syslog, facility `daemon`, in `/var/log/daemon`, with the names `slcollect` and `slissuer` and the process ID. newsyslog moves and deletes the expired lines |

### Operate the services

| Task | Command |
|---|---|
| State, counts, public key, and last log lines | `doas sh /usr/local/share/slcollect/collect_service.sh status` |
| New version from a binary package | Make the package, copy it to the host, extract it, then `doas sh slcollect-VERSION-openbsd-RELEASE-MACHINE/tools/collect_service.sh update` |
| New version from the sources | `python tools/collect_deploy.py USER@HOST` on the workstation, then `doas sh ~/squad_leader_collect/tools/collect_service.sh update` on the host |
| Make a player key | `doas -u _slcollect slcollect key add NAME` |
| Revoke a key | `doas -u _slcollect slcollect key revoke NAME` |
| Find the key of an e-mail address | `doas -u _slcollect slcollect key list` |
| Look at the logs | `grep -E 'slcollect\|slissuer' /var/log/daemon \| tail` |
| Counts of the kept games | `slcollect status /var/slcollect/data` |
| One backup immediately | `doas sh /usr/local/share/slcollect/collect_service.sh backup` |
| Stop or start | `doas rcctl stop slcollect` or `doas rcctl start slcollect` (`slissuer` for the issuer) |
| Remove the services | `doas sh /usr/local/share/slcollect/collect_service.sh uninstall` (the program, the keys, the games, and the backups stay) |

The default paths of `slcollect` are the paths of the service, so it is not necessary to give `-k` to the key commands.

## Make a binary package

A binary package lets you install the collector on a host where you cannot compile. A build host compiles it. The build host and the target host must have the same OpenBSD release and machine type. The executable uses the shared libc and libcrypto of that release. `uname -r` and `uname -m` give the two values.

A static executable is not a solution. OpenBSD does not keep its system interface the same from one release to the next. A static executable from 7.2 stopped with a segmentation fault on 7.8.

1. On the workstation, make the package:

   ```
   python tools/collect_package.py --build-host USER@BUILDHOST --ssh-key ~/.ssh/KEY
   ```

   `SL_COLLECT_BUILD_HOST` and `SL_COLLECT_BUILD_SSH_KEY` can give the two values. The build host must have cc and make (the comp set of OpenBSD), but no root access is necessary.

2. The tool copies the sources to a temporary directory on the build host. It builds the executable and the test program, runs the tests, and makes the package. Then it removes the directory. The package comes back to `dist/`:

   ```
   dist/slcollect-VERSION-openbsd-RELEASE-MACHINE.tgz
   dist/slcollect-VERSION-openbsd-RELEASE-MACHINE.tgz.sha256
   dist/collect_install.sh
   ```

3. Copy the three files to one directory on the target host, for example with scp. On the target host, run the installer as root:

   ```
   doas sh collect_install.sh
   ```

   The installer examines the checksum of the `.tgz` file and extracts it in a temporary directory. If smtpd does not run, it starts smtpd. Then it runs `tools/collect_service.sh install` of the package. If the collector is installed, it runs `update`. Give `install` or `update` to select the command. The installer removes the temporary directory at the end.

4. To do the steps by hand, examine the checksum and extract the package. Then do "Install the service" from step 3, or `update` for a new version. `INSTALL.txt` in the package gives the same steps:

   ```
   sha256 -C slcollect-VERSION-openbsd-RELEASE-MACHINE.tgz.sha256 slcollect-VERSION-openbsd-RELEASE-MACHINE.tgz
   tar -xzf slcollect-VERSION-openbsd-RELEASE-MACHINE.tgz
   ```

The package has these files:

| File | What it is |
|---|---|
| `bin/slcollect` | The executable |
| `bin/test_slcollect` | The test program. The install runs it on the target host |
| `tools/collect_service.sh`, `tools/collect_service/` | The install script, the rc.d scripts, the login classes, and the pf anchor |
| `docs/COLLECTOR.md` | This runbook |
| `BUILD_INFO` | The release, the machine, the compiler, the LibreSSL version, the shared libraries, and the time of the build |
| `SHA256` | The checksums of the two executables |
| `INSTALL.txt` | The steps on the target host |

The package has no key. The install makes the key pair on the target host.

## Player keys

1. Make a key on the collector host:

   ```
   doas -u _slcollect slcollect key add <name>
   ```

   A key name has 1 to 64 of the characters `a-z 0-9 - _ .`. The command writes one line: the key name and the secret. The collector reads the store again when the file changes, so a restart is not necessary.

2. Give the line to the player in a private channel. The player pastes it into the "Player key" field of the launcher. `-o FILE` writes the line to a player file with mode 600.

To stop one key, use `slcollect key revoke <name>`. The index keeps the name of a revoked key, so you can find and remove its games. `slcollect key list` gives each key, its state, and its e-mail address.

Each writer of the key store (the issuer and `slcollect key`) gets the lock file `collect_keys.key.txt.lock` first. The collector only reads the store.

## Keys from the website

A person uses the key form on www.slexpeditionem.com to get a player key. The person gives an e-mail address and a player name. The web server writes the request to its log. The key issuer (`/etc/rc.d/slissuer`) reads the log and sends the key to the e-mail address. When the same address comes again, the issuer sends the same key again. The mail is the check of the address, because only the owner of the mailbox gets the key.

The website has no program that runs for a request: no CGI and no Python on the web server (owner, 2026-12-09). Thus the web server has a smaller attack surface, and the website does not touch the key store.

The e-mail address and the key are unique. Two persons can have the same player name (owner, 2026-12-09). Thus the key name is random, and the key store keeps the player name with the key.

### The request in the log of httpd

The form of `game-sync.html` sends a GET request:

```
GET /keyrequest?email=pat%40example.com&player=pat&website=&consent=yes
```

httpd(8) answers each request on that path with a redirect, and writes one line to its own log. The website `DEPLOY.md` gives the full `httpd.conf`. The part for the key requests:

```
location "/keyrequest" {
	log access "keyrequests.log"
	block return 303 "/game-sync.html?sent=1#key-form"
}
```

One line of `/var/www/logs/keyrequests.log`:

```
www.slexpeditionem.com 203.0.113.7 - - [09/Dec/2026:12:00:00 +0000] "GET /keyrequest?email=pat%40example.com&player=pat&website=&consent=yes HTTP/1.1" 303 0
```

The issuer uses a line only when it agrees with all of these conditions:

- The line has the "common" or the "combined" style of httpd.
- The request is `GET /keyrequest?...` and the answer is 303.
- The query has only the characters of a URL-encoded form. httpd does not encode the query in the log, so this check stops a quote or a space in the query.
- The query has each of `player`, `email`, and `consent` one time. The value of `consent` is `yes`.
- The only other field that the query can have is the trap field `website`. A person does not see that field, so it must be empty. A script that fills each field fills it too.

The issuer ignores a line of a different path. It writes a refused line to its log with its offset, and with no e-mail address.

The issuer keeps the inode and the offset of the log in its state. At each read, it gets the complete new lines. A line with no line end waits for the next read. Each day, newsyslog(8) moves the log to `keyrequests.log.0` and tells httpd to open a new log. When the inode of the log changes, the issuer reads the rest of `keyrequests.log.0` first. The line of `/etc/newsyslog.conf` keeps one used log, with no compression:

```
/var/www/logs/keyrequests.log	root:_slcollect	640  1     *    $D0  B "pkill -USR1 -u root -U root -x httpd"
```

The permissions: root owns the log, the group is `_slcollect`, and the mode is 640. httpd keeps the owner and the mode of the file, and newsyslog makes the next file with the same owner and mode. Other users cannot read the e-mail addresses.

### What the issuer does

For each request, the issuer does these steps:

1. It checks the e-mail address and the player name (3 to 32 of `a-z 0-9 . - _`). It refuses an address with a quoted local part, an IP address literal, a space, or a control character. Thus a request cannot add a mail header.
2. It checks the limits. It refuses a request in three conditions. The address got a mail in the last 15 minutes. The address got 5 mails in 24 hours. The sender address sent more than 10 requests in one hour. When the issuer sent 100 mails in the last hour, a request waits in the queue.
3. It finds the active key of the address in the key store, or it makes a new key. A new key has a random name, `p-` and 10 characters. The e-mail address is not in the key name, because each upload sends the key name and the index keeps it. An address that has only revoked keys gets no key and no mail.
4. It gives the mail to `/usr/sbin/sendmail`, from `keys@slexpeditionem.com`. sendmail puts the mail in the queue of smtpd(8) through its local socket, not through TCP. The mail has the key line and the steps to paste it into the game. The mail does not have the player name. If it had the name, a sender could put text of their own into a mail to a different person.
5. It deletes the request. When sendmail refuses the address for all time (exit 65 or 67), the request goes to `failed/`. After a different failure, the request stays in the queue. The issuer tries again each 5 minutes for 24 hours. Then it goes to `failed/`.

The key store has the e-mail address and the name of each key from the website. The log of the issuer and its state have no e-mail address. The log of httpd has the address for two days at most.

### The mail system

The issuer uses smtpd(8) of OpenBSD. Its default configuration accepts the local mail and sends it to the Internet. When smtpd does not run, sendmail cannot put a mail in the queue, and the requests stay in the queue of the issuer for 24 hours. The install gives a warning if smtpd does not run.

Set these DNS records for `slexpeditionem.com`, or many mail servers put the key mail in the spam folder:

- An SPF record that names the host as a sender.
- DKIM signatures (for example, the package `opensmtpd-filter-dkimsign`), and the DKIM record.
- A DMARC record.
- A PTR record of the host address that agrees with the name that smtpd gives.

### Test the issuer

1. Send the key form of www.slexpeditionem.com with your e-mail address.
2. Look at the log of httpd: `tail -n 1 /var/www/logs/keyrequests.log`. It has the GET line with the answer 303.
3. Look at the log of the issuer: `grep slissuer /var/log/daemon | tail -n 5`. It shows `<request>: key p-... sent (new)`.
4. Paste the line of the mail into the "Player key" field of the game, and play a game. The collector log shows the upload of that key.

## The collector at collect.slexpeditionem.com

The collector is on the OpenBSD host of the website, with the name `collect.slexpeditionem.com`. The two values are in the game from 2026-12-10. Each copy of the game has the name. Thus, with a name of its own, the collector can move to a different host with only a DNS change. Do these steps:

1. Set an A record (and an AAAA record if the host has IPv6) for `collect.slexpeditionem.com` to the host of the website.
2. Do "Install the service" on the host. The install makes a new key pair and writes its public key.
3. Put the public key in `DEFAULT_COLLECTOR_PUBLIC_KEY`, and `collect.slexpeditionem.com:5170` in `DEFAULT_COLLECTOR`, in `src/slcollect/settings.py`. Change the two values together. If the address and the public key are of different collectors, the game sends nothing, and the collector gives no answer.
4. Build the packages again (`python tools/package.py`). The package tool reads the address and the public key in `src/slcollect/settings.py`, and writes the two to `collector.json`. A different address with no `--collector-key` stops the build.
5. Test the issuer (refer to "Test the issuer").

The upload protocol has its own encryption, so a TLS certificate for the name is not necessary.

## Check the kept games

The collector keeps each accepted game in `incoming/`. The workstation plays each game again through the rules core:

1. Copy the data directory to the workstation, for example:

   ```
   scp -r USER@HOST:/var/slcollect/data collected
   ```

2. Play the games again:

   ```
   sl-cli collect verify --data collected
   ```

   Each game goes to `collected/games/` when each recorded hash agrees. It goes to `collected/unverified/` when not (usually a different version of the package), or to `collected/refused/` when it is not a save file of a known scenario. `collected/verified.jsonl` gets one line for each checked game. A game that did not change since its last check is not played again.

3. `sl-cli collect status --data collected` gives the counts and the uploads of each key.

A replay stops at 60 s of processor time (`verify.REPLAY_CPU_SECONDS`), so a game made to find a slow path of the rules cannot hold the check.

## Test games and the test key

The key `motivator` (`motivator.key.txt`) is for the functional tests. Its games stay apart from the games of the owner, on the computer and on the collector:

```
./play.sh --test                     # a test game, the test key, the test data directory
./play.sh --test --agents v1,v2      # computer against computer
```

The test data directory is `~/.local/share/squad-leader-expeditionem-test`. Never send a test game with `rondilley.key.txt`.

## Load tests: the limits of the test key

The limits of one key and of one address stop a load test from one computer. Two settings change them for a test only:

- A key can have its own limits in the key store. A key with no limits of its own has the defaults: 10 packets a minute and 256 MB a day. Give other limits only to the test key:

  ```
  doas -u _slcollect slcollect key limits -r 1000 -q 4096 motivator
  doas -u _slcollect slcollect key limits motivator          # no values: the defaults again
  ```

- `--exempt-address ADDRESS` on `slcollect serve` takes one address out of the limit of 4 connections for each address, and out of the blocks of the guard. Give it only the address of the test computer, in `slcollect_flags` of `/etc/rc.conf.local`, and remove it after the test.

## Make sure that the collector works

The collector has no ping, and it gives no answer to a packet that it does not accept. A connection that sends text gets no byte, and this result is correct. To do a test of the collector, send a game with a key:

```
SL_DATA_DIR=~/.local/share/squad-leader-expeditionem-test \
  sl-cli collect send --url collect.slexpeditionem.com:5170 --key motivator.key.txt \
  --save-dir ~/.local/share/squad-leader-expeditionem-test/games --quiet 0
```

Then examine the results:

- The output of the send gives `1 games sent`, or `1 the collector had` for a game that it sent before.
- The last line of `index.jsonl` on the collector has the game and the key.
- The log has a line `conn=... result=accepted ... key=<key> game=<game> reason="kept, ... command lines"`.

If the send gives `the collector did not take the game`, the log of the collector has the cause: a line with `result=refused` or `result=dropped` and its `reason`.

## Replace the key pair

A new key pair stops each game that has the previous public key. Those games cannot send until they get the new public key. The games stay on the computers of the players and go at the next send that works. Replace the key pair only when the private key is lost or a different person has a copy of it.

1. On the collector, move the previous private key away and make a new one:

   ```
   doas rcctl stop slcollect
   doas mv /var/slcollect/keys/collector_server.key.txt /var/slcollect/keys/retired.key.txt
   doas slcollect server-key new /var/slcollect/keys/collector_server.key.txt
   doas rcctl start slcollect
   ```

   `server-key new` does not replace a file that exists. Thus you cannot replace a key pair by accident.

2. Put the new public key in each place from step 5 of "Install the service": `DEFAULT_COLLECTOR_PUBLIC_KEY`, `collector.json` of each package, and `SL_COLLECTOR_KEY`.
3. Build and send a new package to the players.
4. Do the test in "Make sure that the collector works".
5. Delete the retired key file when it is not necessary.

A person with a copy of the private key can read the packets that they captured on the network. They cannot send a game without a player key. If a different person also has a player key, revoke it.

## The protection against attacks

| Attack | Protection |
|---|---|
| A request parser on the Internet | No HTTP. The collector reads bytes to the half close and decrypts them. Nothing parses data before the decryption. |
| Many connections, or connections that send one byte at a time | One process with `poll(2)` holds the connections, so a slow connection costs no process. Not more than 256 connections in total and 4 from one address. The packet must come in 60 s with no pause of 10 s. The firewall also limits each address. |
| Large packets to use the memory | A packet is not more than 4 MB plus 572 bytes. All of the packets in memory are 256 MB at most. |
| A memory defect in the parser of the body | The parser has no recursion and examines each bound first. A differential test gives thousands of random and changed bodies to the C parser and to the Python reference, and compares each verdict. |
| A deep JSON nest, a very long integer, a float, data out of bounds | The parser refuses each one (refer to "The bounds of a game"). |
| Many long games (has a player key) | 10 packets a minute for each key, and not more than 20,000 commands in a game. |
| Full disk (has a player key) | 256 MB a day for each key. No upload when the disk has less than 1 GiB free. |
| A game_id of a different player | One game_id belongs to the key that sent it first. |
| A captured packet sent again | The nonces of the last 20 minutes are in `nonces.txt`, and they stay after a restart. |
| The names of the player keys and the checks | Each refusal gets no byte, so a sender cannot tell a bad key from a bad body. |
| Log flood and false log lines | 20 lines a minute for the drops before the player key (`--log-limit`), then the count in the stats line. Each accepted upload and each refusal of a sealed packet has its line. No control character and no byte that is not ASCII goes into the log. |
| A broken key store | The collector keeps the last keys that it read. |
| A process that an attacker controls | The collector is in a chroot as `_slcollect`, and it cannot become root again. In the chroot, unveil shows only the data and the key store. pledge lets it use only file and socket calls: no new process, no program, and no new connection out. The server key file is for root only, and no core file holds the private key. The service user has no shell, and pf stops each connection out from that user. |
| A memory defect in a parser | The fuzzer (`collector/test/fuzz_slcollect.c`) gives millions of changed inputs to each parser, with the checks of malloc(3) (`MALLOC_OPTIONS=S`). The network fuzzer sends changed sealed packets to a live collector with the same checks. The executable is PIE, with full RELRO, the stack protector, and no segment that is writable and executable. |
| No free descriptor | The collector stops to accept for one second, so its loop does not turn at full speed. |
| A crash | rc.d does not start the service again. `collect_service.sh status` shows the stopped service, and `rcctl start slcollect` starts it. |
| Lost keys or games | A daily backup. Copy one to a different computer. |

These risks stay:

- An open TCP port answers the TCP handshake, so a scanner can see that port 5170 is open. It gets no byte from the collector. Only a firewall rule that admits only some networks can hide the port.
- A player with a key can send games that are not correct, up to the quotas. The collector keeps them, and then the replay on the workstation finds them. Revoke the key, and remove its games with the index.
- When the key of a player is revoked or above its limits, the player gets no message. The launcher shows only the message `the collector did not take the game`.

## The guard: protection against scans and fuzzing

The collector does not trust a byte of an upload (owner, 2026-11-28). The guard (`collector/guard.c`) counts the refusals and does the actions below.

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

The actions:

- At 20 points in 10 minutes, the collector stops the address. It closes each new connection from that address with no byte. The block is 15 minutes the first time, then 1 hour, 4 hours, and 24 hours. The level goes back to zero after 7 days with no block.
- At 3 strikes in one day, the collector stops the key for 1 day, then 3 days, then 7 days. A key is real, so a strike is a strong sign: the key was stolen, or a person changed the client.
- An IPv6 address counts as its /64 network. An address of `--exempt-address` gets points and events, and no block.
- Each block, each suspension, and each strike puts a line that starts with `ALERT` in the log.
- `security.jsonl` gets 600 events a minute at most, then one count. It goes to `security.jsonl.1` at 50 MB. The memory of the counts has a limit of 100,000 addresses and keys.

Examine the guard:

```
grep ALERT /var/log/daemon
tail -n 20 /var/slcollect/data/security.jsonl
cat /var/slcollect/data/blocks.txt
```

To remove a block or a suspension, stop the collector, remove the line from `blocks.txt`, and start the collector.

## The log of the collector

The collector writes to syslog(3), facility `daemon` (`--syslog-facility` changes it), with the name `slcollect` and its process ID. Each connection gives one line when it closes:

```
slcollect[PID]: conn=ID src=ADDRESS port=PORT result=RESULT bytes_in=N bytes_out=N ms=N [key=NAME] [game=GAME_ID] reason="..."
```

| Result | Level | What it is |
|---|---|---|
| `accepted` | notice | An upload that the collector took. The reason gives `kept` or that the collector had the game, and the number of command lines |
| `refused` | warning | A sealed packet that the collector refused after the decryption. The cause is a bad key or MAC, a used nonce, an incorrect time, a limit of the key, or a bad body. The reason starts with the status |
| `dropped` | info | A packet that does not open, a probe, a slow or broken connection, or the connection limit |
| `blocked` | info | A connection from an address that the guard blocked |

Other lines:

- `stats window ...`: the counts of each minute with connections. `suppressed` is the number of info lines that the limit did not write.
- `stats total ...`: the counts since the start. `kill -USR1` of the collector writes it immediately. It is also the last line at a stop.
- `ALERT ...` (warning): a block or a suspension of the guard.
- Errors of the files and of the key store (err), the start, the key store that was read again, and the stop (notice).

Examine the log:

```
grep 'slcollect\[' /var/log/daemon | tail -n 50
grep 'result=accepted' /var/log/daemon | tail
grep -E 'result=refused|ALERT' /var/log/daemon | tail
doas pkill -USR1 -xf '/usr/local/sbin/slcollect serve.*'
```

The key issuer writes to syslog with the name `slissuer`: a sent key at notice, a refused request at warning, and an error at err.

## The tests

- `cd collector && make test` builds the program and runs its unit tests: the test vectors of RFC 7748 and RFC 5869, the seal, the form of the body, the key store, the log lines, and the guard.
- `tests/collect/test_c_collector.py` runs on the workstation against an OpenBSD host. It uses `SL_COLLECT_TEST_HOST` (`user@host`) and `SL_COLLECT_TEST_SSH_KEY`. It copies `collector/` to a temporary directory on the host, builds it, and runs the unit tests. Then it starts collectors on random ports through ssh tunnels and sends real games with the uploader of the game. It also sends random and changed bodies and log lines to the C parsers and compares each verdict with the Python reference (`collector/test/make_cases.py`). The issuer test uses the real sendmail of the host and reads the mail from the local mailbox.
- The fuzzer: `cd collector && make fuzz FUZZ_SECONDS=600 FUZZ_SEEDS=cases.txt` runs each parser target with `MALLOC_OPTIONS=S`. `python collector/test/make_cases.py cases.txt` on the workstation writes the seeds. The host tests run each target for `SL_COLLECT_FUZZ_SECONDS` (default 20), and the network fuzzer for three times that period against a live collector. Then they make sure that the collector operates, accepts a good upload, and has its descriptors back.

  A crash writes `crash-TARGET.bin`. `./fuzz_slcollect replay TARGET crash-TARGET.bin` gives it again to the parser.
- The host tests also examine the protections of the executable (PIE, full RELRO, the stack protector, no writable code), the start rules, and the log lines. The test of the chroot runs only when the test account has doas on the host (`doas -n true`).
- `tests/collect/test_collect.py` tests the side of the game and of the workstation: the wire, the uploader, the settings, and the replay check.

## Error messages

| Message | Cause | Action |
|---|---|---|
| `the collector did not take the game` (game) | The collector refused the upload. The log of the collector has the cause. | Read the `refused` or `dropped` line of the log. |
| `the collector at ADDRESS took no game` (game) | 3 games in a row got no answer: the player key or the public key of the game can be incorrect, or the key is above its limits. | Compare `slcollect server-key show` with the key of the game, and look at the key with `slcollect key list`. |
| `the collector at ADDRESS did not answer` (game) | The collector does not run, the address is not correct, or a firewall stops the connection. | Start the collector. Make sure of the address and the firewall. |
| `dropped: the body does not open with the collector key` | The game has a different public key from the collector, or the packet is scan traffic. | Compare `slcollect server-key show` with the key of the game. |
| `dropped: ...` (other) | A packet that did not decrypt into an upload. Usually this is scan traffic. | No action is necessary. |
| `refused: key NAME: the key is not known, it is revoked, or the MAC is not correct` | The player key is not in the store, it is revoked, or the HMAC is not correct. | Look at the key with `slcollect key list`. Make a new player key if necessary. |
| `refused: key NAME: more than N uploads in 60 s` or `more than N MB in one day` | The limits of one key. | The game sends the remaining games at the next start. |
| `refused: key NAME: the time of the request is not near the time of the collector` | The clock of the player or of the collector has an error of more than 600 s. | Correct the clock (NTP). |
| `upload from ... refused: less than ... bytes free` | Less than 1 GiB free on the collector. | Make space on the collector. |
| `cannot read the collector key` when the collector starts | The private key file is missing or damaged. | Put the backup copy back. If there is no backup, replace the key pair. |
| `the build or its tests failed` (install) | The compiler or a test of `make test` gave an error. | Read the output above the message. |
| `the package is for OpenBSD R M; this host is ...` (install) | The package comes from a build host of a different release or machine. | Make a package on a build host of the same release and machine. |
| `the checksums of the package do not agree with SHA256` (install) | A file of the package changed after the build. | Copy the package again, and make sure of the checksum of the `.tgz` file. |
| `no cc or make on this host` (install) | The staged sources must have a compiler. | Install a binary package. |
| `the pf rules of /etc/pf.slcollect.conf do not load` | The install script found an error in the pf rules. | Read the error of `pfctl -nf /etc/pf.slcollect.conf`. |
| `/etc/pf.conf does not call the anchor slcollect` | The primary pf rules do not use the anchor, so the limits of the collector are not active. | Add the two anchor lines ("Install the service", step 4). |
