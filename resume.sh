#!/usr/bin/env bash
# Go on with the newest saved game in the 3D window. The save file gives the scenario,
# the seed, and the computer opponent, and the game goes on saving to the same file.
# The Linux equivalent of resume.bat.
#
#   ./resume.sh           your newest game, sent with your key (rondilley.key.txt)
#   ./resume.sh --test    the newest test game, sent with the test key (motivator.key.txt)
#
# At the end of the game, the saved games go to the collector on tars, as in play.sh.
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

last=$(ls -t "$SAVE_DIR"/*.jsonl 2>/dev/null | head -n 1)
if [ -z "$last" ]; then
    echo "There is no saved game in $SAVE_DIR."
    exit 1
fi
echo "Resuming $last"
venv/bin/python -m slcli.main window3d --resume "$last" "$@"
status=$?
if [ -f "$KEY_FILE" ]; then
    venv/bin/python -m slcli.main collect send --url "$COLLECTOR" --key "$KEY_FILE" \
        --save-dir "$SAVE_DIR" --quiet 0 || echo "the send failed; the games go at the next start"
else
    echo "no $KEY_FILE: the games stay in $SAVE_DIR and are not sent"
fi
exit $status
