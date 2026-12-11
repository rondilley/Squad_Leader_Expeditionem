#!/bin/sh
# Send the mail of this OpenBSD host through a relay host (the mail host of the site), so that
# the key issuer (slcollect issuer) can mail the player keys. Run it as root on the host of the
# collector:
#
#   doas sh collect_mail_relay.sh RELAY_HOST [TEST_ADDRESS]
#
# It changes one line of /etc/mail/smtpd.conf:
#
#   action "outbound" relay   ->   action "outbound" relay host smtp://RELAY_HOST
#
# It keeps a copy of the file first (smtpd.conf.before-relay), checks the new file with
# smtpd -n, and puts the copy back if the check fails. Then it restarts smtpd and slissuer.
# With TEST_ADDRESS it sends one test mail from keys@slexpeditionem.com to that address.
set -u

RELAY=${1:-}
TEST=${2:-}
CONF=/etc/mail/smtpd.conf
COPY=$CONF.before-relay
SENDER=keys@slexpeditionem.com

[ -n "$RELAY" ] || { echo "usage: doas sh $0 RELAY_HOST [TEST_ADDRESS]"; exit 2; }
[ "$(id -u)" -eq 0 ] || { echo "run it as root: doas sh $0 $*"; exit 2; }
case "$RELAY" in
  *[!A-Za-z0-9.-]*) echo "$RELAY is not a host name"; exit 2 ;;
esac
nc -z -w 5 "$RELAY" 25 || { echo "$RELAY does not answer on port 25"; exit 1; }

if grep -q "^action \"outbound\" relay host smtp://$RELAY\$" "$CONF"; then
  echo "$CONF relays through $RELAY already"
else
  n=$(grep -c '^action "outbound" relay$' "$CONF")
  [ "$n" -eq 1 ] || { echo "$CONF has no line 'action \"outbound\" relay': change it by hand"; exit 1; }
  [ -f "$COPY" ] || cp -p "$CONF" "$COPY"
  sed "s|^action \"outbound\" relay\$|action \"outbound\" relay host smtp://$RELAY|" "$COPY" > "$CONF.new"
  chmod 644 "$CONF.new"
  if smtpd -n -f "$CONF.new"; then
    mv "$CONF.new" "$CONF"
    echo "$CONF relays through $RELAY (the old file is $COPY)"
  else
    rm -f "$CONF.new"
    echo "the new file is not correct: $CONF is not changed"
    exit 1
  fi
fi

rcctl restart smtpd || exit 1
rcctl check slissuer >/dev/null 2>&1 && rcctl restart slissuer

if [ -n "$TEST" ]; then
  printf 'A test of the mail from %s through %s.\n' "$(hostname)" "$RELAY" |
    mail -r "$SENDER" -s "slexpeditionem mail test" "$TEST"
  sleep 5
  echo "the test mail to $TEST:"
  grep "$TEST" /var/log/maillog | tail -n 3
fi
smtpctl show queue | head -n 5
