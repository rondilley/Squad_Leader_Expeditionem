#!/bin/sh
# The collector of played games and the key issuer as system services, on an OpenBSD host.
# Run it as root on that host, from one of two copies:
#
#   - a binary package from tools/collect_package.py (bin/slcollect, built on a build host of
#     the same OpenBSD release and machine): the install builds nothing, for a host with no
#     compiler or where the owner does not build;
#   - the staged sources from tools/collect_deploy.py: the install builds with cc and make.
#
#   doas sh slcollect-VERSION-openbsd-RELEASE-MACHINE/tools/collect_service.sh install
#
#   doas sh ~/squad_leader_collect/tools/collect_service.sh install    first time: build, user, keys, data, services
#   doas sh ~/squad_leader_collect/tools/collect_service.sh update     install the new program, restart
#   doas sh ~/squad_leader_collect/tools/collect_service.sh status     state, public key, last log lines
#   doas sh ~/squad_leader_collect/tools/collect_service.sh backup     one backup copy now
#   doas sh ~/squad_leader_collect/tools/collect_service.sh uninstall  stop and remove the services (keeps the data)
#
# The collector is one C program, slcollect, that needs only the base system: cc, make, libc,
# and libcrypto of LibreSSL (owner, 2026-12-09: no Python and no package on the host).
#
# The layout:
#   user _slcollect                   a system user with no login
#   /usr/local/sbin/slcollect         the program (root:bin, mode 555)
#   /var/slcollect/keys               the private key and the key store (_slcollect, mode 700)
#   /var/slcollect/data               the games and the index (_slcollect, mode 750)
#   /var/slcollect/issuer             the state, the queue, and the failed requests of the key issuer (mode 700)
#   /var/www/logs/keyrequests.log     the log of the key requests of httpd(8) (root:_slcollect, mode 640)
#   /var/backups/slcollect            the daily backup copies (root, mode 700), 14 are kept
#   /etc/rc.d/slcollect               the collector, port 5170
#   /etc/rc.d/slissuer                the key issuer; mail through sendmail(8) to smtpd(8)
#   /etc/login.conf.d/slcollect, slissuer   the limits of the two services
#   /etc/pf.slcollect.conf            the pf anchor "slcollect": connection limits, no connection out
#   /etc/newsyslog.conf               one line: newsyslog moves keyrequests.log each day, keeps 1
#   /etc/daily.local                  one line: the daily backup
#
# The keys of the players are made on this host: the key issuer adds a key for each request
# of the website, and the owner adds a key with
#   doas -u _slcollect slcollect key add NAME
set -eu

PORT=5170
SERVICE_USER=_slcollect
PROGRAM=/usr/local/sbin/slcollect
STATE=/var/slcollect
KEYS=$STATE/keys
DATA=$STATE/data
ISSUER=$STATE/issuer
REQUEST_LOG=/var/www/logs/keyrequests.log
PF_ANCHOR=/etc/pf.slcollect.conf
BACKUPS=/var/backups/slcollect
KEEP_BACKUPS=14
STAGE="$(cd "$(dirname "$0")/.." && pwd)"
SERVICES="slcollect slissuer"
OWNER="${DOAS_USER:-${SUDO_USER:-}}"
NEWSYSLOG_LINE="$REQUEST_LOG	root:$SERVICE_USER	640  1     *    \$D0  B \"pkill -USR1 -u root -U root -x httpd\""

die() { echo "ERROR $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run this script with doas"
[ "$(uname -s)" = OpenBSD ] || die "this script is for OpenBSD; this host is $(uname -s)"

as_service() {  # run a command as the service user
  su -s /bin/sh "$SERVICE_USER" -c "$*"
}

install_prebuilt() {  # bin/slcollect of a package from tools/collect_package.py
  info="$STAGE/BUILD_INFO"
  [ -f "$info" ] && [ -f "$STAGE/SHA256" ] || die "the package has no BUILD_INFO or SHA256"
  built_release=$(sed -n 's/^release=//p' "$info")
  built_machine=$(sed -n 's/^machine=//p' "$info")
  [ "$built_release" = "$(uname -r)" ] && [ "$built_machine" = "$(uname -m)" ] ||
    die "the package is for OpenBSD $built_release $built_machine; this host is $(uname -r) $(uname -m). Build a package on a host of the same release"
  (cd "$STAGE" && sha256 -q -C SHA256 bin/slcollect bin/test_slcollect) || die "the checksums of the package do not agree with SHA256"
  check=$(mktemp -d /tmp/slcollect-check.XXXXXXXX)
  cp "$STAGE/bin/test_slcollect" "$check/"
  (cd "$check" && ./test_slcollect test) || { rm -rf "$check"; die "the tests of the package failed on this host"; }
  rm -rf "$check"
  install -o root -g bin -m 555 "$STAGE/bin/slcollect" "$PROGRAM.new"
}

build_from_source() {  # collector/ of the staged copy from tools/collect_deploy.py
  command -v cc >/dev/null && command -v make >/dev/null || die "no cc or make on this host: install a package from tools/collect_package.py"
  build=$(mktemp -d /tmp/slcollect-build.XXXXXXXX)
  cp -R "$STAGE/collector/." "$build/"
  echo "building slcollect in $build"
  (cd "$build" && make -s slcollect test_slcollect && ./test_slcollect test) || { rm -rf "$build"; die "the build or its tests failed"; }
  install -o root -g bin -m 555 "$build/slcollect" "$PROGRAM.new"
  rm -rf "$build"
}

install_code() {
  if [ -f "$STAGE/bin/slcollect" ]; then
    install_prebuilt
  elif [ -f "$STAGE/collector/Makefile" ]; then
    build_from_source
  else
    die "no package and no staged sources in $STAGE"
  fi
  "$PROGRAM.new" version >/dev/null || { rm -f "$PROGRAM.new"; die "the new program does not start on this host"; }
  mv -f "$PROGRAM.new" "$PROGRAM"
  install -d -m 755 -o root -g wheel /usr/local/share/slcollect
  install -m 555 -o root -g wheel "$STAGE/tools/collect_service.sh" /usr/local/share/slcollect/collect_service.sh
  [ -f "$STAGE/docs/COLLECTOR.md" ] && install -m 444 -o root -g wheel "$STAGE/docs/COLLECTOR.md" /usr/local/share/slcollect/COLLECTOR.md
  echo "$("$PROGRAM" version) is in $PROGRAM"
}

install_system() {
  install -d -m 755 /etc/login.conf.d
  for name in $SERVICES; do
    install -m 555 -o root -g wheel "$STAGE/tools/collect_service/rc.d/$name" "/etc/rc.d/$name"
    install -m 644 -o root -g wheel "$STAGE/tools/collect_service/login.conf.$name" "/etc/login.conf.d/$name"
  done
  install -m 600 -o root -g wheel "$STAGE/tools/collect_service/slcollect.pf" "$PF_ANCHOR"
  pfctl -nf "$PF_ANCHOR" || die "the pf rules of $PF_ANCHOR do not load"
  if grep -q '^anchor "slcollect"' /etc/pf.conf; then
    pfctl -a slcollect -f "$PF_ANCHOR"
    echo "pf: the anchor slcollect is loaded"
  else
    echo "WARNING /etc/pf.conf does not call the anchor slcollect. Add these lines near its end, then run pfctl -f /etc/pf.conf:"
    echo "  anchor \"slcollect\""
    echo "  load anchor \"slcollect\" from \"$PF_ANCHOR\""
  fi
}

install_request_log() {
  # httpd(8) appends to this file and keeps its owner and mode. newsyslog makes the next file
  # with the same owner and mode, and keeps one old file for the issuer (keyrequests.log.0).
  [ -f "$REQUEST_LOG" ] || touch "$REQUEST_LOG"
  chown root:"$SERVICE_USER" "$REQUEST_LOG"
  chmod 640 "$REQUEST_LOG"
  grep -q "^$REQUEST_LOG[[:space:]]" /etc/newsyslog.conf || printf '%s\n' "$NEWSYSLOG_LINE" >> /etc/newsyslog.conf
  install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$ISSUER"
  grep -q "keyrequest" /etc/httpd.conf 2>/dev/null || echo "WARNING /etc/httpd.conf has no location /keyrequest: see the DEPLOY.md of the website"
  rcctl check smtpd >/dev/null 2>&1 || echo "WARNING smtpd does not run: rcctl enable smtpd && rcctl start smtpd"
}

wait_for_port() {
  i=0
  while [ "$i" -lt 60 ]; do
    netstat -an -p tcp | grep -Eq "\.$PORT .*LISTEN" && return 0
    sleep 0.5
    i=$((i + 1))
  done
  grep slcollect /var/log/daemon | tail -n 30 || true
  die "the collector does not listen on port $PORT"
}

public_key() {
  "$PROGRAM" server-key show "$KEYS/collector_server.key.txt"
}

secure_layout() {
  # The collector starts as root and does chroot(2) to $STATE: each directory to it must be
  # of root and not writable by a group or other users (the collector checks this). The
  # server key is for root only: the collector reads it before it becomes $SERVICE_USER.
  chown root:wheel "$STATE"
  chmod 755 "$STATE"
  if [ -f "$KEYS/collector_server.key.txt" ]; then
    chown root:wheel "$KEYS/collector_server.key.txt"
    chmod 600 "$KEYS/collector_server.key.txt"
  fi
}

cmd_install() {
  if ! getent passwd "$SERVICE_USER" >/dev/null; then
    useradd -L daemon -r 900..999 -g =uid -d /var/empty -s /sbin/nologin -c "Squad Leader Expeditionem collector" "$SERVICE_USER"
  fi
  install -d -m 755 -o root -g wheel "$STATE"
  install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$KEYS"
  install -d -m 750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA"
  install -d -m 700 -o root -g wheel "$BACKUPS"
  install_code
  install_system
  install_request_log

  if [ ! -f "$KEYS/collector_server.key.txt" ]; then
    "$PROGRAM" server-key new "$KEYS/collector_server.key.txt" >/dev/null
    echo "a NEW key pair: put its public key in the game (docs/COLLECTOR.md)"
  fi
  secure_layout

  # The owner can read the games (group _slcollect), not the keys.
  if [ -n "$OWNER" ]; then
    usermod -G "$SERVICE_USER" "$OWNER"
    echo "$OWNER is in the group $SERVICE_USER and can read $DATA after the next login"
  fi

  grep -q "collect_service.sh backup" /etc/daily.local 2>/dev/null || echo "/usr/local/share/slcollect/collect_service.sh backup" >> /etc/daily.local
  rcctl enable slcollect slissuer
  rcctl start slcollect slissuer
  wait_for_port
  cmd_backup
  echo "the collector is a service on port $PORT. Its public key:"
  public_key
}

cmd_update() {
  [ -f /etc/rc.d/slcollect ] || die "the services are not installed; run: install"
  install_code
  install_system
  install_request_log
  secure_layout
  rcctl enable slcollect slissuer
  rcctl restart slcollect slissuer
  wait_for_port
  echo "the collector and the key issuer run the new program"
}

cmd_status() {
  rcctl check slcollect || true
  rcctl check slissuer || true
  echo "key requests in the queue: $(find "$ISSUER/queue" -maxdepth 1 -name '*.req' 2>/dev/null | wc -l | tr -d ' '), failed: $(find "$ISSUER/failed" -maxdepth 1 -name '*.req' 2>/dev/null | wc -l | tr -d ' ')"
  if pfctl -a slcollect -sr 2>/dev/null | grep -q .; then echo "pf: the anchor slcollect has rules"; else echo "pf: the anchor slcollect is EMPTY"; fi
  "$PROGRAM" status "$DATA" || true
  public_key || true
  grep -E 'slcollect|slissuer' /var/log/daemon | tail -n 10 || true
}

cmd_backup() {
  install -d -m 700 -o root -g wheel "$BACKUPS"
  target="$BACKUPS/slcollect-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
  parts="keys data"
  [ -d "$ISSUER" ] && parts="$parts issuer"
  # shellcheck disable=SC2086
  (umask 077 && tar -czf "$target" -C "$STATE" $parts)
  echo "backup: $target"
  ls -1t "$BACKUPS"/slcollect-*.tar.gz | tail -n +"$((KEEP_BACKUPS + 1))" | xargs -r rm -f
}

cmd_uninstall() {
  rcctl stop slissuer slcollect 2>/dev/null || true
  rcctl disable slissuer slcollect 2>/dev/null || true
  for name in $SERVICES; do rm -f "/etc/rc.d/$name" "/etc/login.conf.d/$name"; done
  pfctl -a slcollect -F rules 2>/dev/null || true
  echo "the services are removed. The program stays in $PROGRAM, the keys and the games in $STATE,"
  echo "the backups in $BACKUPS, and the user $SERVICE_USER stays. Remove by hand the anchor lines"
  echo "of /etc/pf.conf, the line of /etc/newsyslog.conf, and the line of /etc/daily.local."
}

case "${1:-}" in
  install) cmd_install ;;
  update) cmd_update ;;
  status) cmd_status ;;
  backup) cmd_backup ;;
  uninstall) cmd_uninstall ;;
  *) sed -n '2,17p' "$0"; exit 2 ;;
esac
