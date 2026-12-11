#!/bin/sh
# The test of the collector as root, on an OpenBSD host: the parts that a test account with no
# root cannot test. Put this script in one directory with slcollect, fuzz_slcollect (built on
# this host: cd collector && make slcollect fuzz_slcollect), and seeds.txt (from
# collector/test/make_cases.py), then run it:
#
#   doas sh collect_root_test.sh [FUZZ_SECONDS]
#
# It changes nothing on the host outside one new directory, /var/slcollect-test.XXXXXXXX,
# which it removes at the end. The collector runs there in a chroot as the user nobody, on a
# random port of 127.0.0.1 only. It checks:
#
#   - the start as root: chroot, the user and the group (real, effective, saved), the detach;
#   - that the user of the collector cannot read the server key;
#   - an upload in the chroot, and its file as the user of the collector;
#   - the lines in /var/log/daemon (the real syslog);
#   - the network fuzzer against the collector in its chroot, with the checks of malloc(3);
#   - SIGUSR1 and SIGTERM;
#   - the refusals at the start: a chroot directory that a group can write, --no-chroot as
#     root, and root as the user of the collector.
#
# The report goes to the terminal and to root_test_report.txt in the directory of the script.
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
PROGRAM=$HERE/slcollect
FUZZ=$HERE/fuzz_slcollect
SEEDS=$HERE/seeds.txt
REPORT=$HERE/root_test_report.txt
FUZZ_SECONDS=${1:-60}
TEST_USER=nobody
FAILS=0
JAIL=
PID=

say() { echo "$*" | tee -a "$REPORT"; }
pass() { say "PASS $*"; }
fail() { say "FAIL $*"; FAILS=$((FAILS + 1)); }
check() {  # check "what" command...
  what=$1
  shift
  if "$@" >/dev/null 2>&1; then pass "$what"; else fail "$what"; fi
}

cleanup() {
  [ -n "$PID" ] && kill "$PID" 2>/dev/null
  pkill -f "slcollect serve .*--port $PORT " 2>/dev/null
  case "$JAIL" in
    /var/slcollect-test.????????) rm -rf "$JAIL" ;;
  esac
}

: > "$REPORT"
[ "$(id -u)" -eq 0 ] || { echo "run it as root: doas sh $0"; exit 2; }
[ "$(uname -s)" = OpenBSD ] || { echo "this host is not OpenBSD"; exit 2; }
for f in "$PROGRAM" "$FUZZ" "$SEEDS"; do
  [ -f "$f" ] || { echo "$f is missing"; exit 2; }
done
getent passwd "$TEST_USER" >/dev/null || { echo "no user $TEST_USER"; exit 2; }
PORT=$((20000 + $(jot -r 1 0 19999)))
trap cleanup EXIT INT TERM

say "collector root test, $(date -u +%Y-%m-%dT%H:%M:%SZ), $(uname -srm), $("$PROGRAM" version)"
say "sha256 $(sha256 -q "$PROGRAM") slcollect"
say "sha256 $(sha256 -q "$FUZZ") fuzz_slcollect"

# ------------------------------------------------------------------ the chroot directory
JAIL=$(mktemp -d /var/slcollect-test.XXXXXXXX) || { echo "mktemp failed"; exit 2; }
chmod 755 "$JAIL"
install -d -o "$TEST_USER" -g wheel -m 700 "$JAIL/data" "$JAIL/keys"
PUBLIC=$("$PROGRAM" server-key new "$JAIL/keys/server.key.txt")
chown root:wheel "$JAIL/keys/server.key.txt"
chmod 600 "$JAIL/keys/server.key.txt"
"$PROGRAM" key add -k "$JAIL/keys/keys.key.txt" tester > "$JAIL/player.txt"
"$PROGRAM" key limits -k "$JAIL/keys/keys.key.txt" -r 100000 -q 100000 tester >/dev/null
chown "$TEST_USER" "$JAIL/keys/keys.key.txt"
say "chroot $JAIL, user $TEST_USER, port $PORT, public key $PUBLIC"

FLAGS="serve --user $TEST_USER --chroot $JAIL --data $JAIL/data --keys $JAIL/keys/keys.key.txt --server-key $JAIL/keys/server.key.txt --bind 127.0.0.1 --port $PORT --exempt-address 127.0.0.1"

# ------------------------------------------------------------------ the start as root
if env MALLOC_OPTIONS=S "$PROGRAM" $FLAGS; then
  pass "the start as root gives exit 0 after it detaches"
else
  fail "the start as root"
fi
sleep 1
PID=$(pgrep -f "slcollect serve .*--port $PORT ")
if [ -z "$PID" ]; then
  fail "the collector runs"
  say "the last lines of /var/log/daemon:"
  tail -n 20 /var/log/daemon | tee -a "$REPORT"
  exit 1
fi
pass "the collector runs, pid $PID"

uid=$(id -u "$TEST_USER")
gid=$(id -g "$TEST_USER")
ids=$(ps -o uid=,ruid=,svuid=,gid=,rgid=,svgid= -p "$PID" | tr -s ' ' | sed 's/^ //')
say "ids of the process (uid ruid svuid gid rgid svgid): $ids"
check "each user ID is $TEST_USER ($uid) and each group ID is $gid" \
  test "$ids" = "$uid $uid $uid $gid $gid $gid"
check "the parent is init (the collector detached)" test "$(ps -o ppid= -p "$PID" | tr -d ' ')" = 1
check "no terminal" test "$(ps -o tt= -p "$PID" | tr -d ' ')" = "??"
fstat -p "$PID" > "$JAIL/fstat.txt" 2>&1
check "fstat shows a root directory (the chroot)" awk '$4 == "root" {found = 1} END {exit !found}' "$JAIL/fstat.txt"
check "the user of the collector cannot read the server key" \
  sh -c "! su -s /bin/sh $TEST_USER -c 'cat $JAIL/keys/server.key.txt' 2>/dev/null"
check "the collector holds no open file of the server key" \
  sh -c "! grep -q server.key.txt $JAIL/fstat.txt"

# ------------------------------------------------------------------ an upload in the chroot
answer=$("$FUZZ" send 127.0.0.1 "$PORT" "$PUBLIC" "$JAIL/player.txt" "$SEEDS" 2>&1)
say "answer: $answer"
check "the collector in its chroot accepts an upload" sh -c "echo '$answer' | grep -q '\"accepted\": true'"
game=$(ls "$JAIL/data/incoming" 2>/dev/null | head -n 1)
check "the game is in data/incoming" test -n "$game"
[ -n "$game" ] && check "the game file is of the user $TEST_USER" \
  test "$(stat -f %Su "$JAIL/data/incoming/$game")" = "$TEST_USER"

# ------------------------------------------------------------------ syslog
sleep 1
grep "slcollect\[$PID\]" /var/log/daemon > "$JAIL/syslog.txt"
check "syslog has the start line with the chroot and the user" grep -q "chroot $JAIL, user $TEST_USER" "$JAIL/syslog.txt"
check "syslog has the line of the accepted upload" grep -q "result=accepted" "$JAIL/syslog.txt"
say "the syslog lines of the collector:"
sed 's/^/  /' "$JAIL/syslog.txt" | tee -a "$REPORT"

# ------------------------------------------------------------------ the network fuzzer
i=0
: > "$JAIL/fuzz-keys.txt"
while [ "$i" -lt 40 ]; do
  "$PROGRAM" key add -k "$JAIL/keys/keys.key.txt" "fz$i" >> "$JAIL/fuzz-keys.txt"
  "$PROGRAM" key limits -k "$JAIL/keys/keys.key.txt" -r 100000 -q 100000 "fz$i" >/dev/null
  i=$((i + 1))
done
chown "$TEST_USER" "$JAIL/keys/keys.key.txt"
sleep 2
before=$(fstat -p "$PID" | wc -l | tr -d ' ')
seed=$(jot -r 1 1 2147483647)
say "the network fuzzer: $FUZZ_SECONDS s, seed $seed"
out=$("$FUZZ" net 127.0.0.1 "$PORT" "$PUBLIC" "$JAIL/fuzz-keys.txt" "$FUZZ_SECONDS" "$seed" "$SEEDS" 2>&1)
rc=$?
say "$out"
check "the network fuzzer finds no fault" test "$rc" -eq 0
check "the collector is alive after the fuzzer" kill -0 "$PID"
n=0
while [ "$(fstat -p "$PID" | wc -l | tr -d ' ')" -gt "$before" ] && [ "$n" -lt 30 ]; do
  sleep 1
  n=$((n + 1))
done
check "the collector has its descriptors back ($before lines of fstat)" \
  test "$(fstat -p "$PID" | wc -l | tr -d ' ')" -le "$before"
say "memory of the collector: $(ps -o rss= -p "$PID" | tr -d ' ') kB"
answer=$("$FUZZ" send 127.0.0.1 "$PORT" "$PUBLIC" "$JAIL/player.txt" "$SEEDS" 2>&1)
check "the collector accepts an upload after the fuzzer" sh -c "echo '$answer' | grep -q '\"accepted\": true'"

# ------------------------------------------------------------------ signals
kill -USR1 "$PID"
sleep 1
check "SIGUSR1 writes the total counts" sh -c "grep 'slcollect\[$PID\]' /var/log/daemon | grep -q 'stats total'"
kill -TERM "$PID"
n=0
while kill -0 "$PID" 2>/dev/null && [ "$n" -lt 10 ]; do sleep 1; n=$((n + 1)); done
check "SIGTERM stops the collector" sh -c "! kill -0 $PID 2>/dev/null"
check "syslog has the stop line" sh -c "grep 'slcollect\[$PID\]' /var/log/daemon | grep -q 'the collector stops'"
PID=

# ------------------------------------------------------------------ the refusals at the start
chmod 775 "$JAIL"
out=$("$PROGRAM" $FLAGS 2>&1)
rc=$?
check "a chroot directory that a group can write stops the start" \
  sh -c "[ $rc -eq 1 ] && echo '$out' | grep -q 'no group and no other user can write'"
chmod 755 "$JAIL"
out=$("$PROGRAM" $FLAGS --no-chroot 2>&1)
rc=$?
check "--no-chroot as root stops the start" sh -c "[ $rc -eq 1 ] && echo '$out' | grep -q 'must chroot'"
out=$("$PROGRAM" $(echo "$FLAGS" | sed "s/--user $TEST_USER/--user root/") 2>&1)
rc=$?
check "root as the user of the collector stops the start" sh -c "[ $rc -eq 1 ] && echo '$out' | grep -q 'is root'"

say "$FAILS failures"
chmod 644 "$REPORT"
[ "$FAILS" -eq 0 ]
