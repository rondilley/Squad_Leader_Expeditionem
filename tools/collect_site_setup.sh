#!/bin/sh
# Connect the key request form of www.slexpeditionem.com to the key issuer (slcollect issuer),
# with no CGI. Run it as root on the web host:
#
#   doas sh collect_site_setup.sh
#
# 1. /etc/httpd.conf: in the TLS server of www.slexpeditionem.com, a location /keyrequest that
#    writes each request to /var/www/logs/keyrequests.log and answers 303 to
#    /game-sync.html?sent=1#key-form. The issuer reads that log.
# 2. game-sync.html: the form sends GET /keyrequest (it sent POST /cgi-bin/keyrequest.py), and
#    the sentence about "a different computer" agrees with the issuer on this host.
# 3. js/site.js: the handler that sent the form with fetch and waited for JSON goes. The
#    browser sends the form itself; the page shows the "sent" message for ?sent=1 already.
#
# It keeps a copy of each file (NAME.before-keyrequest), checks httpd.conf with httpd -n, and
# puts the copy back if a check fails. A file that has the change already stays as it is.
set -u

CONF=/etc/httpd.conf
SITE=/var/www/htdocs/www.slexpeditionem.com
PAGE=$SITE/game-sync.html
SCRIPT=$SITE/js/site.js
LOG=/var/www/logs/keyrequests.log
FAILS=0

[ "$(id -u)" -eq 0 ] || { echo "run it as root: doas sh $0"; exit 2; }
for f in "$CONF" "$PAGE" "$SCRIPT"; do
  [ -f "$f" ] || { echo "$f is missing"; exit 2; }
done

keep() { [ -f "$1.before-keyrequest" ] || cp -p "$1" "$1.before-keyrequest"; }

# ------------------------------------------------------------------ 1. httpd.conf
if grep -q 'location "/keyrequest"' "$CONF"; then
  echo "$CONF has the location /keyrequest already"
else
  n=$(grep -c '^[[:space:]]*root "/htdocs/www.slexpeditionem.com"' "$CONF")
  [ "$n" -eq 1 ] || { echo "$CONF: not one root line of www.slexpeditionem.com ($n): change it by hand"; exit 1; }
  keep "$CONF"
  awk '{ print }
    /^[[:space:]]*root "\/htdocs\/www.slexpeditionem.com"/ {
      print "\tlocation \"/keyrequest\" {"
      print "\t\tlog access \"keyrequests.log\""
      print "\t\tblock return 303 \"/game-sync.html?sent=1#key-form\""
      print "\t}"
    }' "$CONF.before-keyrequest" > "$CONF.new"
  chmod 644 "$CONF.new"
  if httpd -n -f "$CONF.new"; then
    mv "$CONF.new" "$CONF"
    echo "$CONF has the location /keyrequest (the old file is $CONF.before-keyrequest)"
  else
    rm -f "$CONF.new"
    echo "the new httpd.conf is not correct: $CONF is not changed"
    exit 1
  fi
fi
if [ ! -f "$LOG" ]; then
  install -o root -g _slcollect -m 640 /dev/null "$LOG"
fi

# ------------------------------------------------------------------ 2. game-sync.html
if grep -q 'method="get" action="/keyrequest"' "$PAGE"; then
  echo "$PAGE sends GET /keyrequest already"
else
  keep "$PAGE"
  sed -e 's|method="post" action="/cgi-bin/keyrequest.py"|method="get" action="/keyrequest"|' \
      -e 's|A process on a different computer reads the requests, checks them, and makes one key for each person. No key is made or kept on this web server.|A process of the project reads the requests, checks them, and makes one key for each person.|' \
      "$PAGE.before-keyrequest" > "$PAGE.new"
  if grep -q 'method="get" action="/keyrequest"' "$PAGE.new"; then
    chmod 644 "$PAGE.new"
    chown root:bin "$PAGE.new"
    mv "$PAGE.new" "$PAGE"
    echo "$PAGE sends GET /keyrequest"
  else
    rm -f "$PAGE.new"
    echo "FAIL $PAGE has no form tag to change: change it by hand"
    FAILS=$((FAILS + 1))
  fi
fi

# ------------------------------------------------------------------ 3. site.js
if ! grep -q 'if (form && window.fetch) {' "$SCRIPT"; then
  echo "$SCRIPT has no fetch handler of the form"
else
  keep "$SCRIPT"
  # Leave out the lines from the fetch handler to the last line, then put the last line back.
  awk '/^  if \(form && window\.fetch\) \{/ { skip = 1 } !skip { print }' "$SCRIPT.before-keyrequest" > "$SCRIPT.new"
  echo '})();' >> "$SCRIPT.new"
  if [ "$(tail -n 1 "$SCRIPT.before-keyrequest")" = '})();' ] && grep -q 'query.get("sent")' "$SCRIPT.new"; then
    chmod 644 "$SCRIPT.new"
    chown root:bin "$SCRIPT.new"
    mv "$SCRIPT.new" "$SCRIPT"
    echo "$SCRIPT lets the browser send the form"
  else
    rm -f "$SCRIPT.new"
    echo "FAIL $SCRIPT has an unknown form: change it by hand"
    FAILS=$((FAILS + 1))
  fi
fi

rcctl reload httpd || rcctl restart httpd || FAILS=$((FAILS + 1))
rcctl check slissuer || echo "WARNING the issuer does not run: rcctl start slissuer"
echo "$FAILS failures"
[ "$FAILS" -eq 0 ]
