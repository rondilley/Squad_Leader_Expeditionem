#!/bin/sh
# Put new game packages on the download page of www.slexpeditionem.com. Run it as root on the
# web host, in the directory that holds the new files:
#
#   doas sh site_downloads.sh
#
# The directory holds SHA256SUMS.txt, each package that it names, and download.html (the page
# with the new sizes and SHA-256 values). The script:
#
# 1. checks each package against SHA256SUMS.txt, and checks that download.html shows each value;
# 2. copies the files that it replaces (download.html, downloads/*) to /var/www/site-backup/TIME,
#    which is not under htdocs, so httpd does not serve the copies;
# 3. installs the packages and SHA256SUMS.txt in downloads/ and download.html in the site, as
#    root:bin with mode 0644;
# 4. checks the installed files against SHA256SUMS.txt again.
#
# A package that is in downloads/ and not in SHA256SUMS.txt stays (in the backup also).
set -u

SITE=/var/www/htdocs/www.slexpeditionem.com
DL=$SITE/downloads
HERE=$(cd "$(dirname "$0")" && pwd)
BACKUP=/var/www/site-backup/$(date +%Y%m%dT%H%M%S)

[ "$(id -u)" -eq 0 ] || { echo "run it as root: doas sh $0"; exit 2; }
[ -d "$DL" ] || { echo "$DL is missing"; exit 2; }
for f in SHA256SUMS.txt download.html; do
  [ -f "$HERE/$f" ] || { echo "$HERE/$f is missing"; exit 2; }
done

# ------------------------------------------------------------------ 1. checks
cd "$HERE" || exit 2
names=$(awk 'NF == 2 { print $2 }' SHA256SUMS.txt)
[ -n "$names" ] || { echo "SHA256SUMS.txt names no package"; exit 1; }
for n in $names; do
  case $n in */*|.*) echo "SHA256SUMS.txt: bad name $n"; exit 1;; esac
  [ -f "$n" ] || { echo "$n is missing"; exit 1; }
  want=$(awk -v n="$n" '$2 == n { print $1 }' SHA256SUMS.txt)
  got=$(sha256 -q "$n")
  [ "$want" = "$got" ] || { echo "$n: SHA-256 is $got, SHA256SUMS.txt has $want"; exit 1; }
  grep -q "$want" download.html || { echo "download.html does not show the SHA-256 of $n"; exit 1; }
  grep -q "downloads/$n" download.html || { echo "download.html has no link to downloads/$n"; exit 1; }
  echo "checked $n"
done

# ------------------------------------------------------------------ 2. backup
mkdir -p "$BACKUP/downloads" || exit 1
cp -p "$SITE/download.html" "$BACKUP/" || exit 1
for f in "$DL"/*; do
  [ -f "$f" ] && { cp -p "$f" "$BACKUP/downloads/" || exit 1; }
done
echo "the old files are in $BACKUP"

# ------------------------------------------------------------------ 3. install
for n in $names SHA256SUMS.txt; do
  install -o root -g bin -m 0644 "$n" "$DL/$n" || exit 1
done
install -o root -g bin -m 0644 download.html "$SITE/download.html" || exit 1

# ------------------------------------------------------------------ 4. check again
FAILS=0
for n in $names; do
  want=$(awk -v n="$n" '$2 == n { print $1 }' SHA256SUMS.txt)
  if [ "$(sha256 -q "$DL/$n")" = "$want" ]; then echo "installed $DL/$n"; else echo "FAIL: $DL/$n"; FAILS=$((FAILS + 1)); fi
done
cmp -s download.html "$SITE/download.html" || { echo "FAIL: $SITE/download.html"; FAILS=$((FAILS + 1)); }
ls -l "$DL" "$SITE/download.html"
[ "$FAILS" -eq 0 ] && echo "done, 0 failures" || echo "$FAILS failures"
exit "$FAILS"
