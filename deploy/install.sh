#!/bin/bash
# Set up (or repair) the jukebox on a Raspberry Pi. Safe to run again at any time.
#
#   sudo deploy/install.sh            full install
#   sudo deploy/install.sh units      only re-render and reload the systemd units
#
# Settings: jukebox.env in the repo folder (created from deploy/jukebox.env.example).

main() {
  NEEDS_REBOOT=0
  set -euo pipefail
  source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
  [[ $EUID -eq 0 ]] || die "Run with sudo: sudo $0 $*"

  if [[ ! -f "$ENV_FILE" ]]; then
    cp "$APP_DIR/deploy/jukebox.env.example" "$ENV_FILE"
    log "Created $ENV_FILE with the default settings"
  fi
  load_env
  chown "$JUKEBOX_USER": "$ENV_FILE"

  case "${1:-all}" in
    units)
      install_units
      return
      ;;
    all) ;;
    *) die "Unknown command $1" ;;
  esac

  log "Installing the jukebox for user $JUKEBOX_USER in $APP_DIR"
  install_packages
  install_node
  configure_system
  configure_settings
  install_app
  install_controls
  install_downloads
  install_screen
  install_units
  log ""
  log "Done. Status:  systemctl status 'jukebox-*' sonos-http-api"
  log "      Logs:    journalctl -f -u 'jukebox-*' -u sonos-http-api"
  if [[ "$ENABLE_CARDS" == 1 ]]; then
    log "      Cards:   http://$(hostname).local:8090 on your phone or computer"
  fi
  if [[ "${SHARE_READY:-0}" == 1 ]]; then
    log "      Sonos:   for BBC Sounds cards, add the downloads to Sonos once: in the Sonos app,"
    log "               Settings > System > Music Library > Add Shared Folder (on a computer:"
    log "               Manage > Music Library Settings), folder \\\\$(hostname -I | cut -d' ' -f1)\\Jukebox,"
    log "               user sonos, password: sudo cat $SHARE_PASSWORD"
  fi
  if [[ "$DISPLAY_MODE" == kiosk ]] && systemctl is-active --quiet display-manager; then
    log "Reboot to start the display in kiosk mode: sudo reboot"
  elif [[ "$NEEDS_REBOOT" == 1 ]]; then
    log "Reboot to finish setting up: sudo reboot"
  fi
}

# yt-dlp, for the card maker's BBC Sounds downloads, in its own virtual environment: it has to
# be kept up to date (update.sh does, nightly), and nothing else should move with it
install_downloads() {
  [[ "$ENABLE_CARDS" == 1 ]] || return 0
  log "== Installing yt-dlp, for BBC Sounds downloads"
  if [[ ! -x "$APP_DIR/.venv-downloads/bin/python" ]]; then
    as_user python3 -m venv "$APP_DIR/.venv-downloads"
  fi
  as_user "$APP_DIR/.venv-downloads/bin/pip" install --quiet --disable-pip-version-check \
    --upgrade yt-dlp mutagen || warn "Couldn't install yt-dlp: BBC Sounds downloads won't work"
  share_downloads
}

# The downloads, shared read-only with Samba as "Jukebox", for the Sonos speakers to play from
# as a music library (so they show each programme's title and artwork). Only the "sonos" account
# can use it, with a password made here and kept in $SHARE_PASSWORD.
SHARE_PASSWORD=/etc/samba/jukebox-sonos-password
share_downloads() {
  log "== Sharing the downloads with Sonos (Samba)"
  install -d -o "$JUKEBOX_USER" -g "$JUKEBOX_USER" -m 0700 /var/lib/jukebox/media
  id sonos >/dev/null 2>&1 ||
    useradd --system --no-create-home --shell /usr/sbin/nologin sonos
  if [[ ! -s "$SHARE_PASSWORD" ]]; then
    (umask 077 && python3 -c 'import secrets; print(secrets.token_hex(12))' >"$SHARE_PASSWORD")
  fi
  local password
  password="$(cat "$SHARE_PASSWORD")"
  printf '%s\n%s\n' "$password" "$password" | smbpasswd -s -a sonos >/dev/null

  [[ -f /etc/samba/smb.conf.before-jukebox ]] ||
    cp /etc/samba/smb.conf /etc/samba/smb.conf.before-jukebox 2>/dev/null || true
  local conf=/etc/samba/smb.conf.new
  sed "s|@USER@|$JUKEBOX_USER|g" "$APP_DIR/deploy/system/smb.conf" >"$conf"
  if testparm -s "$conf" >/dev/null 2>&1; then
    mv "$conf" /etc/samba/smb.conf
    systemctl disable --now nmbd 2>/dev/null || true # only needed for old-style name lookups
    systemctl enable --quiet smbd
    systemctl restart smbd
    SHARE_READY=1
  else
    rm -f "$conf"
    warn "The Samba settings didn't check out; the downloads aren't shared with Sonos"
  fi
}

install_packages() {
  log "== Installing system packages"
  local packages=(
    git curl ca-certificates build-essential python3 python3-venv
    pcscd libpcsclite1 libpcsclite-dev libacsccid1 i2c-tools
  )
  if [[ "$DISPLAY_MODE" != none ]]; then
    packages+=(python3-pil python3-aiohttp python3-requests)
  fi
  if [[ "$DISPLAY_MODE" == kiosk ]]; then
    # Drawn straight to the framebuffer: no X server, just fonts for the track names
    packages+=(fonts-dejavu-core fontconfig)
  elif [[ "$DISPLAY_MODE" == desktop ]]; then
    packages+=(python3-tk python3-pil.imagetk)
  fi
  if [[ "$ENABLE_CARDS" == 1 ]]; then
    # Card maker: web server, PDF sheets, and Andika, a font made for children learning to read
    packages+=(python3-aiohttp python3-pil python3-reportlab fonts-sil-andika fonts-dejavu-core)
    # BBC Sounds downloads: ffmpeg tidies up what yt-dlp downloads, and Samba shares them with
    # the Sonos speakers as a music library
    packages+=(ffmpeg samba)
  fi
  [[ "$OS_SECURITY_UPDATES" == 1 ]] && packages+=(unattended-upgrades)

  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${packages[@]}"
  # Backlight control for the HyperPixel: RPi.GPIO, or its lgpio-based stand-in on newer OSes
  if [[ "$DISPLAY_MODE" != none ]]; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-rpi-lgpio 2>/dev/null ||
      DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-rpi.gpio ||
      warn "Couldn't install RPi.GPIO: the display's backlight won't switch off"
  fi
}

install_node() {
  local major=0
  if command -v node >/dev/null; then
    major="$(node -p 'process.versions.node.split(".")[0]')"
  fi
  if ((major >= 20)); then
    log "== Node.js $(node -v) is installed"
    return
  fi
  log "== Installing Node.js 22"
  if [[ "$(uname -m)" == armv6l ]]; then
    die "This Pi (ARMv6) isn't supported by current Node.js. Install Node.js 20+ yourself and run this again."
  fi
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q nodejs
}

install_file() { # source destination
  install -D -m 0644 "$1" "$2"
}

configure_system() {
  log "== Configuring the system"
  local system="$APP_DIR/deploy/system"

  # Card reader: keep kernel NFC drivers off it; let plugdev use pcscd (Trixie+)
  install_file "$system/blacklist-nfc.conf" /etc/modprobe.d/blacklist-nfc.conf
  if [[ -d /etc/polkit-1/rules.d ]]; then
    install_file "$system/60-pcscd.rules" /etc/polkit-1/rules.d/60-pcscd.rules
  fi

  # I2C: only load i2c-dev. Don't enable the Pi's main I2C bus (raspi-config do_i2c): the
  # HyperPixel uses those pins for the display. Its breakout has its own bus.
  echo i2c-dev >/etc/modules-load.d/jukebox-i2c.conf
  modprobe i2c-dev || true

  local groups=(plugdev i2c gpio video input render tty)
  for group in "${groups[@]}"; do
    getent group "$group" >/dev/null && usermod -aG "$group" "$JUKEBOX_USER"
  done

  # Shared status files, small logs, hardware watchdog
  sed "s|@USER@|$JUKEBOX_USER|g" "$system/tmpfiles.conf" >/etc/tmpfiles.d/jukebox.conf
  systemd-tmpfiles --create /etc/tmpfiles.d/jukebox.conf
  install_file "$system/journald.conf" /etc/systemd/journald.conf.d/jukebox.conf
  systemctl restart systemd-journald || true
  install_file "$system/watchdog.conf" /etc/systemd/system.conf.d/jukebox-watchdog.conf

  enable_memory_limits

  # Wi-Fi power saving causes dropouts
  if [[ -d /etc/NetworkManager/conf.d ]]; then
    install_file "$system/wifi-powersave.conf" /etc/NetworkManager/conf.d/jukebox-wifi-powersave.conf
  fi

  if [[ "$DISPLAY_MODE" == kiosk ]]; then
    # Let the display switch the backlight
    install_file "$system/backlight.rules" /etc/udev/rules.d/90-jukebox-backlight.rules
    udevadm control --reload && udevadm trigger --subsystem-match=backlight || true
    # No desktop: boot to the console, and the display service takes over the first screen
    # (log in over SSH, or on another console with Ctrl+Alt+F2)
    systemctl set-default multi-user.target
    systemctl disable getty@tty1.service 2>/dev/null || true
  fi

  if [[ "$TRIM_SERVICES" == 1 ]]; then
    local unit
    for unit in bluetooth.service hciuart.service cups.service cups-browsed.service \
      ModemManager.service triggerhappy.service; do
      if systemctl list-unit-files "$unit" >/dev/null 2>&1 &&
        systemctl is-enabled "$unit" >/dev/null 2>&1; then
        log "Disabling $unit to save memory"
        systemctl disable --now "$unit" || true
      fi
    done
  fi

  if [[ "$OS_SECURITY_UPDATES" == 1 ]]; then
    printf '%s\n' 'APT::Periodic::Update-Package-Lists "1";' \
      'APT::Periodic::Unattended-Upgrade "1";' >/etc/apt/apt.conf.d/20auto-upgrades
  fi
}

# Raspberry Pi's kernel starts with memory accounting off (cgroup_disable=memory), so systemd
# can't apply the services' MemoryHigh/MemoryMax limits. Turn it on; it takes a reboot.
enable_memory_limits() {
  local cmdline=/boot/firmware/cmdline.txt
  [[ -f "$cmdline" ]] || return 0
  grep -qw 'cgroup_enable=memory' "$cmdline" && return 0
  cp "$cmdline" "$cmdline.before-jukebox"
  sed -i '1 s/$/ cgroup_enable=memory/' "$cmdline" # cmdline.txt must stay one line
  NEEDS_REBOOT=1
  log "Turned on memory limits for the jukebox services (after the next reboot)"
}

configure_settings() {
  log "== Settings"
  if [[ ! -f "$APP_DIR/usersettings.json" ]]; then
    as_user cp "$APP_DIR/usersettings.json.example" "$APP_DIR/usersettings.json"
    local room=""
    if [[ -t 0 ]]; then
      read -r -p "Sonos room to play in, as named in the Sonos app: " room
    fi
    if [[ -n "$room" ]]; then
      as_user python3 - "$APP_DIR/usersettings.json" "$room" <<'PY'
import json, sys
path, room = sys.argv[1], sys.argv[2]
with open(path) as f:
    settings = json.load(f)
settings["sonos_room"] = room
with open(path, "w") as f:
    json.dump(settings, f, indent=2)
    f.write("\n")
PY
    fi
    log "Created usersettings.json: check the room and controls in it"
  fi

  local api_settings="$APP_DIR/sonos-http-api.settings.json"
  if [[ ! -f "$api_settings" ]]; then
    # Keep any settings.json from an earlier, hand-made setup
    local old="$APP_DIR/node_modules/sonos-http-api/settings.json"
    if [[ -f "$old" && ! -L "$old" ]]; then
      cp "$old" "$api_settings"
      log "Moved sonos-http-api settings to $api_settings"
    else
      cp "$APP_DIR/deploy/sonos-http-api.settings.json.example" "$api_settings"
    fi
    chown "$JUKEBOX_USER": "$api_settings"
  fi
  # Presets live outside node_modules, which every update replaces
  local presets="$APP_DIR/presets"
  install -d -o "$JUKEBOX_USER" -g "$JUKEBOX_USER" "$presets"
  local old_presets="$APP_DIR/node_modules/sonos-http-api/presets"
  if [[ -d "$old_presets" && ! -L "$old_presets" ]]; then
    find "$old_presets" -maxdepth 1 -name '*.json' ! -name 'example.json' \
      -exec cp -n -t "$presets" {} + 2>/dev/null || true
    chown -R "$JUKEBOX_USER": "$presets"
  fi
  python3 - "$api_settings" "$presets" <<'PY'
import json, sys
path, presets = sys.argv[1], sys.argv[2]
with open(path) as f:
    settings = json.load(f)
if settings.get("presetDir") != presets:
    settings["presetDir"] = presets
    with open(path, "w") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
PY
  if [[ "$DISPLAY_MODE" != none ]] && ! grep -q '"webhook"' "$api_settings"; then
    warn "$api_settings has no webhook: add \"webhook\": \"http://localhost:8080/\" so the display updates instantly"
  fi
}

install_app() {
  log "== Installing the NFC program and Sonos HTTP API"
  # npm ci, but into a staging folder first, so a failed download can't leave a broken app
  "$APP_DIR/deploy/update.sh" install-node-modules
}

install_controls() {
  [[ "$ENABLE_CONTROLS" == 1 ]] || return 0
  log "== Installing the controls"
  if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
    as_user python3 -m venv "$APP_DIR/.venv"
  fi
  as_user "$APP_DIR/.venv/bin/pip" install --quiet --disable-pip-version-check --no-deps \
    -r "$APP_DIR/controls/requirements.txt"

  # Holding previous + next restarts the Pi: allow this user exactly that command. Checked
  # with visudo first, as a broken sudoers file can lock everyone out of sudo.
  local rule
  rule=/tmp/jukebox-sudoers.$$
  sed "s|@USER@|$JUKEBOX_USER|g" "$APP_DIR/deploy/system/sudoers-reboot" >"$rule"
  if [[ -x /usr/bin/systemctl ]] && visudo -cqf "$rule"; then
    install -m 0440 "$rule" /etc/sudoers.d/jukebox-reboot
  else
    warn "Couldn't allow restarting from the buttons"
  fi
  rm -f "$rule"
}

install_screen() {
  [[ "$DISPLAY_MODE" != none ]] || return 0
  log "== Installing music-screen-api"
  if [[ ! -d "$SCREEN_DIR/.git" ]]; then
    as_user git clone "$SCREEN_REPO" "$SCREEN_DIR"
  fi
  if [[ ! -f "$SCREEN_DIR/sonos_settings.py" ]]; then
    local room
    room="$(setting sonos_room)"
    as_user sed -e "s|^room_name_for_highres = .*|room_name_for_highres = \"${room//\"/}\"|" \
      -e 's|^log_file = |# log_file = |' \
      "$SCREEN_DIR/sonos_settings.py.example" >"$SCREEN_DIR/sonos_settings.py"
    chown "$JUKEBOX_USER": "$SCREEN_DIR/sonos_settings.py"
    log "Created $SCREEN_DIR/sonos_settings.py for room $room (logs go to the journal)"
  fi
}

install_units() {
  log "== Installing systemd services"
  local node
  node="$(command -v node)"
  local unit
  for unit in "$APP_DIR"/deploy/systemd/*; do
    sed -e "s|@USER@|$JUKEBOX_USER|g" -e "s|@APP_DIR@|$APP_DIR|g" \
      -e "s|@SCREEN_DIR@|$SCREEN_DIR|g" -e "s|@NODE@|$node|g" \
      "$unit" >"/etc/systemd/system/$(basename "$unit")"
  done
  chmod +x "$APP_DIR"/deploy/*.sh
  systemctl daemon-reload

  local enable=(sonos-http-api jukebox-nfc jukebox-health.timer)
  local disable=()
  [[ "$ENABLE_CONTROLS" == 1 ]] && enable+=(jukebox-controls) || disable+=(jukebox-controls)
  [[ "$DISPLAY_MODE" == kiosk ]] && enable+=(jukebox-display) || disable+=(jukebox-display)
  [[ "$ENABLE_CARDS" == 1 ]] && enable+=(jukebox-cards jukebox-restart.path) ||
    disable+=(jukebox-cards jukebox-restart.path)
  [[ "$AUTO_UPDATE" == 1 ]] && enable+=(jukebox-update.timer) || disable+=(jukebox-update.timer)

  systemctl enable "${enable[@]}"
  ((${#disable[@]})) && systemctl disable --now "${disable[@]}" 2>/dev/null || true

  # Start (or restart onto new code) everything. The display waits for a reboot if a desktop is
  # still running (jukebox_services leaves it out then).
  local service
  for service in $(jukebox_services); do
    systemctl restart "$service"
  done
  systemctl start jukebox-health.timer
  [[ "$ENABLE_CARDS" == 1 ]] && systemctl start jukebox-restart.path
  [[ "$AUTO_UPDATE" == 1 ]] && systemctl start jukebox-update.timer
  return 0
}

main "$@"
