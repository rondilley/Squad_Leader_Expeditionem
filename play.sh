#!/usr/bin/env bash
# Start a game in the 3D window: you play the Russians of lib01 against the normal computer opponent.
# The Linux equivalent of play.bat.
#
#   ./play.sh                          your game, sent with your key (rondilley.key.txt)
#   ./play.sh --test                   a test game, sent with the test key (motivator.key.txt)
#   ./play.sh --test --agents v1,v2    any other argument goes to sl-cli window3d
#
# Each game saves to a data directory, and at the end of the game the saved games go to the
# collector on tars, in each mode (person against person, person against computer, and
# computer against computer). Before the game, the games that did not go before go. A send
# that fails does not stop the game, and the game goes at the next start. The test mode has
# its own data directory and key, so the test games stay apart from the owner's games.
cd "$(dirname "$0")" || exit 1

COLLECTOR="172.20.1.175:5170"              # tars.uberadmin.com, sl-cli collect serve (TCP, no HTTP)
DATA_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}"
KEY_FILE="rondilley.key.txt"
export SL_DATA_DIR="$DATA_ROOT/squad-leader-expeditionem"
if [ "${1:-}" = "--test" ]; then
    shift
    KEY_FILE="motivator.key.txt"
    export SL_DATA_DIR="$DATA_ROOT/squad-leader-expeditionem-test"
    echo "test mode: key $KEY_FILE, data in $SL_DATA_DIR"
fi
SAVE_DIR="$SL_DATA_DIR/games"
mkdir -p "$SAVE_DIR"

send_games() {
    if [ ! -f "$KEY_FILE" ]; then
        echo "no $KEY_FILE: the games stay in $SAVE_DIR and are not sent"
        return 0
    fi
    venv/bin/python -m slcli.main collect send --url "$COLLECTOR" --key "$KEY_FILE" \
        --save-dir "$SAVE_DIR" --quiet "$1" || echo "the send failed; the games go at the next start"
}

send_games 30
venv/bin/python -m slcli.main window3d --scenario lib01_grain_office --agent normal --save-dir "$SAVE_DIR" "$@"
status=$?
send_games 0
exit $status
