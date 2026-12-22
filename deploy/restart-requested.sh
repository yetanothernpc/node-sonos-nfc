#!/bin/bash
# Restarts what the card maker's Jukebox tab asked for. The card maker doesn't run as root, so
# it writes service names into /run/jukebox/restart-request, and jukebox-restart.path starts
# this when the file appears. Only the names on the list below are acted on; "reboot" restarts
# the Pi. Keep the list in step with RESTARTABLE in cards/jukebox.py.
set -u

REQUEST="${JUKEBOX_RESTART_REQUEST:-/run/jukebox/restart-request}" # changeable for the tests
ALLOWED=" sonos-http-api jukebox-nfc pcscd jukebox-controls jukebox-display jukebox-cards "

# A plain file only: the jukebox user owns /run/jukebox, so don't follow a link it left there
[[ -f "$REQUEST" && ! -L "$REQUEST" ]] || {
  rm -f "$REQUEST"
  exit 0
}
names="$(head -c 512 "$REQUEST")"
rm -f "$REQUEST"

units=()
reboot=0
for name in $names; do
  if [[ "$name" == reboot ]]; then
    reboot=1
  elif [[ "$ALLOWED" == *" $name "* ]]; then
    units+=("$name.service")
  else
    echo "Ignoring a request to restart '$name': not on the list"
  fi
done

if ((reboot)); then
  echo "The card maker asked for the Pi to restart"
  exec systemctl reboot
fi
if ((${#units[@]})); then
  echo "The card maker asked for a restart of: ${units[*]}"
  systemctl try-restart "${units[@]}"
fi
