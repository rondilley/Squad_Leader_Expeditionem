"""The collection of played games, for the training of the computer players.

The packaged game saves each game to the player's disk (`slhost.savegame`). When the player
agreed at the first start (`settings`), the uploader (`client`) sends each game to the
collector. The collector is a program in C on an OpenBSD host (`collector/` at the root of the
tree, owner 2026-12-09): it checks the key of the player, the exact form of the game, and the
limits, and it keeps the game. The workstation plays each kept game again through the core
(`verify`, `sl-cli collect verify`) on a copy of the data.

A game is its seed, its switches, and its command log, so the save file is the whole record:
the trainer makes each position and each decision again from it. Each command line has its
source (`human`, `agent`, `route`, `forced`), so the decisions of a person are known.

The wire (`wire`, protocol 3) is plain TCP: one packet sealed to the public key of the
collector, with an HMAC by the key of the player (`keys`).
"""
