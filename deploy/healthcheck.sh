#!/bin/bash
# Jukebox health check, run every 2 minutes by jukebox-health.timer. Looks for the ways the
# jukebox gets stuck that systemd can't see on its own, and fixes them:
#
#   * Sonos HTTP API not answering, or it has lost track of the speakers -> restart it
#   * no card reader seen for a while (pcscd wedged, reader replugged) -> restart pcscd + NFC
#   * display not answering -> restart it
#   * a service gave up -> start it again
#   * network down -> restart Wi-Fi; as a last resort reboot
#   * disk nearly full -> trim logs and caches
#
# Repeated failures are counted ("strikes") so one slow answer doesn't cause a restart.

main() {
  set -uo pipefail
  source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
  load_env

  STRIKES=/run/jukebox-health
  PERSIST=/var/lib/jukebox
  mkdir -p "$STRIKES" "$PERSIST"

  # Leave things alone while an update is restarting services
  if ! flock -n "$PERSIST/update.lock" true 2>/dev/null; then
    log "Update in progress, skipping health check"
    return 0
  fi

  check_services
  check_sonos_api
  check_card_reader
  [[ "$DISPLAY_MODE" == kiosk ]] && check_display
  check_network
  check_disk
  return 0
}

# Count a failure for $1; print the new count
strike() {
  local file="$STRIKES/$1" count
  count=$(($(cat "$file" 2>/dev/null || echo 0) + 1))
  echo "$count" >"$file"
  echo "$count"
}
clear_strikes() { rm -f "$STRIKES/$1"; }

# True if $1 hasn't happened within the last $2 seconds; marks it as happening now
not_within() {
  local file="$PERSIST/health-last-$1" now last
  now=$(date +%s)
  last=$(cat "$file" 2>/dev/null || echo 0)
  ((now - last >= $2)) || return 1
  echo "$now" >"$file"
}

uptime_s() { cut -d. -f1 /proc/uptime; }

check_services() {
  local service
  for service in $(jukebox_services); do
    if systemctl is-failed --quiet "$service"; then
      # Exit code 78 is a settings mistake: restarting won't help, someone has to fix it
      if [[ "$(systemctl show -p ExecMainStatus --value "$service")" == 78 ]]; then
        warn "$service stopped because of a settings problem: journalctl -u $service"
        continue
      fi
      log "$service had failed, starting it again"
      systemctl reset-failed "$service"
      systemctl start "$service"
    fi
  done
}

check_sonos_api() {
  systemctl is-active --quiet sonos-http-api || return 0
  local api zones
  api="$(setting sonos_http_api http://127.0.0.1:5005)"
  zones="$(curl -fsS -m 10 "${api%/}/zones" 2>/dev/null)"
  # After a network blip it can keep running with no speakers ("[]")
  if [[ "$zones" == *roomName* ]]; then
    clear_strikes sonos-api
    return
  fi
  if (($(strike sonos-api) >= 2)); then
    log "Sonos HTTP API isn't answering or sees no speakers, restarting it"
    systemctl restart sonos-http-api
    clear_strikes sonos-api
  fi
}

check_card_reader() {
  local status=/run/jukebox/nfc-status.json
  systemctl is-active --quiet jukebox-nfc || return 0
  [[ -f "$status" ]] || return 0
  # readers and how long ago that number last changed
  local result
  result="$(python3 - "$status" <<'PY'
import json, sys, datetime
s = json.load(open(sys.argv[1]))
since = datetime.datetime.fromisoformat(s["readers_since"].replace("Z", "+00:00"))
age = (datetime.datetime.now(datetime.timezone.utc) - since).total_seconds()
print(s.get("readers", 0), int(age))
PY
  )" || return 0
  local readers age
  read -r readers age <<<"$result"
  if ((readers == 0 && age > 180)); then
    # At most every 30 minutes: if the reader is simply unplugged, don't churn
    if not_within restart-pcscd 1800; then
      log "No card reader for ${age}s, restarting pcscd and the NFC program"
      systemctl restart pcscd
      systemctl restart jukebox-nfc
    fi
  fi
}

check_display() {
  systemctl is-active --quiet jukebox-display || return 0
  # Give it time to start
  local since
  since=$(systemctl show -p ActiveEnterTimestampMonotonic --value jukebox-display)
  (($(uptime_s) - since / 1000000 > 120)) || return 0
  if curl -fsS -m 10 -o /dev/null http://127.0.0.1:8080/status; then
    clear_strikes display
  elif (($(strike display) >= 3)); then
    log "Display isn't answering, restarting it"
    systemctl restart jukebox-display
    clear_strikes display
  fi
}

check_network() {
  local gateway
  gateway="$(ip route show default 2>/dev/null | awk '/default/ {print $3; exit}')"
  if [[ -n "$gateway" ]] && ping -c 2 -W 3 "$gateway" >/dev/null 2>&1; then
    clear_strikes network
    return
  fi
  local strikes
  strikes=$(strike network)
  # Checks are 2 minutes apart
  if ((strikes == 2 || strikes == 5)); then
    log "Network is down, restarting Wi-Fi"
    if command -v nmcli >/dev/null; then
      nmcli radio wifi off && sleep 3 && nmcli radio wifi on
    else
      systemctl restart networking 2>/dev/null || true
    fi
  fi
  local limit=$((REBOOT_AFTER_NETWORK_DOWN_MIN / 2))
  if ((REBOOT_AFTER_NETWORK_DOWN_MIN > 0 && strikes >= limit && $(uptime_s) > 1800)); then
    if not_within reboot 21600; then
      log "Network down for ${REBOOT_AFTER_NETWORK_DOWN_MIN} minutes, rebooting"
      clear_strikes network
      systemctl reboot
    fi
  fi
}

check_disk() {
  local used
  used=$(df --output=pcent / | tail -1 | tr -dc 0-9)
  ((used >= 95)) || return 0
  log "Disk ${used}% full, trimming logs and caches"
  journalctl --vacuum-size=20M >/dev/null 2>&1
  apt-get clean
  as_user npm cache clean --force >/dev/null 2>&1
  rm -rf "$APP_DIR/node_modules.old" "$APP_DIR/.staging"
}

main "$@"
