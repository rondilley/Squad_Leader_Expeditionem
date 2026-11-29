#!/usr/bin/env bash
# The collector of played games as a system service, for a collector on the Internet.
# Run it as root on the collector host, from the staged copy that tools/collect_deploy.py makes:
#
#   sudo bash ~/squad_leader_collect/tools/collect_service.sh install    first time: user, code, keys, data, service
#   sudo bash ~/squad_leader_collect/tools/collect_service.sh update     new code from the staged copy, restart
#   sudo bash ~/squad_leader_collect/tools/collect_service.sh keys       new key store from the staged copy
#   sudo bash ~/squad_leader_collect/tools/collect_service.sh status     state, public key, last log lines
#   sudo bash ~/squad_leader_collect/tools/collect_service.sh backup     one backup copy now
#   sudo bash ~/squad_leader_collect/tools/collect_service.sh uninstall  stop and remove the service (keeps the data)
#
# The layout:
#   user slcollect                  a system user with no login and no sudo
#   /opt/slcollect/venv             the code (owner root, read-only for the service)
#   /var/lib/slcollect/keys         the private key and the key store (slcollect, mode 700)
#   /var/lib/slcollect/data         the games and the index (slcollect, mode 750, group slcollect)
#   /var/backups/slcollect          the daily backup copies (root, mode 700), 14 are kept
#   slcollect.service               systemd: sandbox, limits, restart; loads slcollect.nft
#
# The first install moves the one-off collector (tools/collect_server.sh) to the service: it
# copies its key pair, its key store, and its games, so the public key does not change.
set -euo pipefail

PORT=5170
SERVICE_USER=slcollect
OPT=/opt/slcollect
STATE=/var/lib/slcollect
KEYS=$STATE/keys
DATA=$STATE/data
BACKUPS=/var/backups/slcollect
KEEP_BACKUPS=14
STAGE="$(cd "$(dirname "$0")/.." && pwd)"
UNITS=(slcollect.service slcollect-backup.service slcollect-backup.timer)

die() { echo "ERROR $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run this script with sudo"

owner_home() {
  local user="${SUDO_USER:-}"
  [ -n "$user" ] && getent passwd "$user" | cut -d: -f6
}

install_code() {
  [ -f "$STAGE/pyproject.toml" ] && [ -d "$STAGE/src/slcollect" ] || die "no staged copy in $STAGE; run tools/collect_deploy.py first"
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' || die "python3 is older than 3.12"
  mkdir -p "$OPT"
  rm -rf "$OPT/app"
  mkdir -p "$OPT/app"
  cp -r "$STAGE/src" "$STAGE/pyproject.toml" "$STAGE/README.md" "$STAGE/constraints.txt" "$OPT/app/"
  [ -x "$OPT/venv/bin/python" ] || python3 -m venv "$OPT/venv"
  echo "installing the code in $OPT/venv"
  "$OPT/venv/bin/python" -m pip install -q --disable-pip-version-check --no-cache-dir "$OPT/app" -c "$OPT/app/constraints.txt"
  install -m 644 "$STAGE/tools/collect_service/slcollect.nft" "$OPT/slcollect.nft"
  install -m 755 "$STAGE/tools/collect_service.sh" "$OPT/collect_service.sh"
  [ -f "$STAGE/docs/COLLECTOR.md" ] && install -m 644 "$STAGE/docs/COLLECTOR.md" "$OPT/COLLECTOR.md"
  chown -R root:root "$OPT"
  nft -c -f "$OPT/slcollect.nft" || die "the nftables rules of slcollect.nft do not load"
}

install_units() {
  for unit in "${UNITS[@]}"; do
    install -m 644 "$STAGE/tools/collect_service/$unit" "/etc/systemd/system/$unit"
  done
  systemctl daemon-reload
}

private_copy() {  # source target: a file for the service user only, written in one step
  install -m 600 -o "$SERVICE_USER" -g "$SERVICE_USER" "$1" "$2.new"
  mv -f "$2.new" "$2"
}

stop_one_off() {
  local pidfile="$STAGE/collect.pid" pid
  [ -f "$pidfile" ] || return 0
  pid=$(cat "$pidfile")
  if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q "collect serve"; then
    echo "stopping the one-off collector ($pid)"
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
  fi
  rm -f "$pidfile"
}

wait_for_port() {
  for _ in $(seq 1 60); do
    if ss -ltnH "sport = :$PORT" | grep -q .; then return 0; fi
    if ! systemctl is-active -q slcollect; then break; fi
    sleep 0.5
  done
  journalctl -u slcollect -n 30 --no-pager || true
  die "the service does not listen on port $PORT"
}

public_key() {
  runuser -u "$SERVICE_USER" -- "$OPT/venv/bin/sl-cli" collect server-key show --server-key "$KEYS/collector_server.key.txt"
}

cmd_install() {
  getent passwd "$SERVICE_USER" >/dev/null || useradd --system --home-dir "$STATE" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
  install -d -m 755 -o root -g root "$STATE"
  install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$KEYS"
  install -d -m 750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$DATA"
  install -d -m 700 -o root -g root "$BACKUPS"
  install_code

  # The key pair and the key store of the one-off collector, so the public key does not change.
  if [ ! -f "$KEYS/collector_server.key.txt" ]; then
    if [ -f "$STAGE/collector_server.key.txt" ]; then
      private_copy "$STAGE/collector_server.key.txt" "$KEYS/collector_server.key.txt"
      echo "the key pair of the one-off collector is in $KEYS"
    else
      runuser -u "$SERVICE_USER" -- "$OPT/venv/bin/sl-cli" collect server-key new --server-key "$KEYS/collector_server.key.txt"
      echo "a NEW key pair: put its public key in the game (docs/COLLECTOR.md)"
    fi
  fi
  [ -f "$KEYS/collect_keys.key.txt" ] || private_copy "$STAGE/collect_keys.key.txt" "$KEYS/collect_keys.key.txt"

  # The games of the one-off collector.
  local home old
  home=$(owner_home || true)
  old="${home:+$home/squad_leader_collect_data}"
  stop_one_off
  if [ -n "$old" ] && [ -d "$old" ] && [ -z "$(ls -A "$DATA")" ]; then
    echo "copying the games from $old to $DATA"
    cp -a "$old/." "$DATA/"
    chown -R "$SERVICE_USER:$SERVICE_USER" "$DATA"
    chmod -R u+rwX,g+rX,g-w,o-rwx "$DATA"
  fi

  # The owner can read the games (group slcollect), not the keys.
  if [ -n "${SUDO_USER:-}" ]; then
    usermod -a -G "$SERVICE_USER" "$SUDO_USER"
    echo "$SUDO_USER is in the group $SERVICE_USER and can read $DATA after the next login"
  fi

  install_units
  if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
    ufw allow "$PORT/tcp" comment "squad leader collector" >/dev/null
    echo "ufw lets port $PORT/tcp in"
  fi
  systemctl enable --now slcollect.service slcollect-backup.timer
  wait_for_port
  cmd_backup
  # The private key now lives only in $KEYS and in the backups, not in the home of the owner.
  if [ -f "$STAGE/collector_server.key.txt" ]; then
    shred -u "$STAGE/collector_server.key.txt" 2>/dev/null || rm -f "$STAGE/collector_server.key.txt"
    echo "the staged copy of the private key in $STAGE is deleted"
  fi
  echo "the collector is a service on port $PORT"
  public_key
}

cmd_update() {
  [ -f /etc/systemd/system/slcollect.service ] || die "the service is not installed; run: install"
  install_code
  install_units
  systemctl restart slcollect.service
  wait_for_port
  echo "the collector runs the new code"
}

cmd_keys() {
  [ -f "$STAGE/collect_keys.key.txt" ] || die "no staged key store in $STAGE"
  private_copy "$STAGE/collect_keys.key.txt" "$KEYS/collect_keys.key.txt"
  echo "the collector reads the new key store at the next upload (no restart)"
}

cmd_status() {
  systemctl --no-pager status slcollect.service | head -n 12 || true
  systemctl --no-pager list-timers slcollect-backup.timer | head -n 3 || true
  nft list table inet slcollect >/dev/null 2>&1 && echo "nftables: the table slcollect is loaded" || echo "nftables: the table slcollect is NOT loaded"
  public_key || true
  journalctl -u slcollect -n 10 --no-pager || true
}

cmd_backup() {
  install -d -m 700 -o root -g root "$BACKUPS"
  local target
  target="$BACKUPS/slcollect-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
  (umask 077 && tar -czf "$target" -C "$STATE" keys data)
  echo "backup: $target"
  ls -1t "$BACKUPS"/slcollect-*.tar.gz | tail -n +"$((KEEP_BACKUPS + 1))" | xargs -r rm -f
}

cmd_uninstall() {
  systemctl disable --now slcollect.service slcollect-backup.timer 2>/dev/null || true
  for unit in "${UNITS[@]}"; do rm -f "/etc/systemd/system/$unit"; done
  systemctl daemon-reload
  nft delete table inet slcollect 2>/dev/null || true
  echo "the service is removed. The keys and the games stay in $STATE, the backups in $BACKUPS,"
  echo "and the user $SERVICE_USER stays. Remove them by hand when you do not need them."
}

case "${1:-}" in
  install) cmd_install ;;
  update) cmd_update ;;
  keys) cmd_keys ;;
  status) cmd_status ;;
  backup) cmd_backup ;;
  uninstall) cmd_uninstall ;;
  *) sed -n '2,12p' "$0"; exit 2 ;;
esac
