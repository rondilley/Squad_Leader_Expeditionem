#!/bin/sh
# The installer of a binary package of the collector (tools/collect_package.py), for an OpenBSD
# host where the owner does not build. Put it in one directory with the package and its
# checksum file, then run it as root:
#
#   doas sh collect_install.sh            install the first time, or update an installed collector
#   doas sh collect_install.sh install    the first install: user, keys, data, services
#   doas sh collect_install.sh update     install the new program and restart the services
#
# It checks the .tgz with its .sha256 file, extracts it in a temporary directory, and runs
# tools/collect_service.sh of the package. That script checks the release, the machine, and the
# checksums of the programs, and runs the tests of the package before it installs anything.
# The temporary directory is removed at the end.
set -eu

die() { echo "ERROR $*" >&2; exit 1; }

here=$(cd "$(dirname "$0")" && pwd)
[ "$(uname -s)" = OpenBSD ] || die "this host is $(uname -s), not OpenBSD"
[ "$(id -u)" -eq 0 ] || die "run it as root: doas sh $0 ${1:-}"

case "${1:-}" in
  "") if [ -x /usr/local/sbin/slcollect ]; then action=update; else action=install; fi ;;
  install|update) action=$1 ;;
  *) die "usage: doas sh $0 [install|update]" ;;
esac

count=0
for f in "$here"/slcollect-*-openbsd-*.tgz; do
  [ -f "$f" ] || continue
  package=$f
  count=$((count + 1))
done
[ "$count" -eq 1 ] || die "$here must hold one slcollect-*-openbsd-*.tgz package; it holds $count"
name=$(basename "$package" .tgz)
[ -f "$package.sha256" ] || die "no $name.tgz.sha256 next to the package"
(cd "$here" && sha256 -q -C "$name.tgz.sha256" "$name.tgz") || die "the checksum of $name.tgz does not agree with $name.tgz.sha256"

work=$(mktemp -d /tmp/slcollect-install.XXXXXXXX)
trap 'rm -rf "$work"' EXIT
tar -xzf "$package" -C "$work"
[ -f "$work/$name/tools/collect_service.sh" ] || die "the package has no tools/collect_service.sh"
cat "$work/$name/BUILD_INFO"

if [ "$action" = install ] && ! rcctl check smtpd >/dev/null 2>&1; then
  echo "starting smtpd for the key mail"
  rcctl enable smtpd
  rcctl start smtpd
fi
echo "collect_service.sh $action"
sh "$work/$name/tools/collect_service.sh" "$action"
