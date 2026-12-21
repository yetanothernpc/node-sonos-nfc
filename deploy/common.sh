# shellcheck shell=bash disable=SC2034
# Shared helpers for install.sh, update.sh and healthcheck.sh. Source, don't run.

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$APP_DIR/jukebox.env"

log() { echo "$*"; }
warn() { echo "WARNING: $*" >&2; }
die() {
  echo "ERROR: $*" >&2
  exit 1
}

load_env() {
  # Defaults, overridden by jukebox.env
  JUKEBOX_USER=""
  SCREEN_DIR=""
  SCREEN_REPO="https://github.com/hankhank10/music-screen-api.git"
  DISPLAY_MODE="kiosk"
  ENABLE_CONTROLS=1
  ENABLE_CARDS=1
  AUTO_UPDATE=1
  UPDATE_SCREEN=1
  OS_SECURITY_UPDATES=1
  TRIM_SERVICES=1
  REBOOT_AFTER_NETWORK_DOWN_MIN=20
  if [[ -f "$ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$ENV_FILE"
  fi
  if [[ -z "$JUKEBOX_USER" ]]; then
    JUKEBOX_USER="${SUDO_USER:-$(stat -c %U "$APP_DIR")}"
  fi
  JUKEBOX_HOME="$(getent passwd "$JUKEBOX_USER" | cut -d: -f6)"
  [[ -n "$JUKEBOX_HOME" ]] || die "User $JUKEBOX_USER doesn't exist"
  SCREEN_DIR="${SCREEN_DIR:-$JUKEBOX_HOME/music-screen-api}"
}

# Run a command as the jukebox user
as_user() {
  if [[ "$(id -un)" == "$JUKEBOX_USER" ]]; then
    "$@"
  else
    runuser -u "$JUKEBOX_USER" -- "$@"
  fi
}

# Read a value from usersettings.json (falls back to the example): setting name [default]
setting() {
  local file="$APP_DIR/usersettings.json"
  [[ -f "$file" ]] || file="$APP_DIR/usersettings.json.example"
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or sys.argv[3])' \
    "$file" "$1" "${2:-}" 2>/dev/null || echo "${2:-}"
}

jukebox_services() {
  local services=(sonos-http-api jukebox-nfc)
  [[ "$ENABLE_CONTROLS" == 1 ]] && services+=(jukebox-controls)
  [[ "$ENABLE_CARDS" == 1 ]] && services+=(jukebox-cards)
  # Until the first reboot into kiosk mode the desktop still has the screen
  if [[ "$DISPLAY_MODE" == kiosk ]] && ! systemctl is-active --quiet display-manager; then
    services+=(jukebox-display)
  fi
  echo "${services[@]}"
}
