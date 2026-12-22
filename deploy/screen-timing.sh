#!/usr/bin/env bash
# Switch the HyperPixel 4.0 Square between Raspberry Pi OS's driver and the timing of
# Pimoroni's old driver, to see whether the old timing stops the screen flickering.
#
#   sudo deploy/screen-timing.sh                  # which one is in use
#   sudo deploy/screen-timing.sh old              # old timing, with the old clock edge
#   sudo deploy/screen-timing.sh old-normal-edge  # old timing, today's clock edge
#   sudo deploy/screen-timing.sh standard         # back to Raspberry Pi OS's driver
#
# Then reboot. See display/screen_timing.py for exactly what changes in config.txt.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mode="${1:-status}"

if [[ "$mode" == status ]]; then
  exec python3 -I "$APP_DIR/display/screen_timing.py" status
fi
if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo $0 $mode" >&2
  exit 1
fi

case "$mode" in
  old | old-normal-edge)
    if ! python3 -c 'import gpiod; from gpiod.line import Value' 2>/dev/null; then
      echo "Installing python3-libgpiod, to send the panel its setup commands"
      DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-libgpiod
    fi
    ;;
  standard) ;;
  *)
    echo "Usage: sudo $0 [status | old | old-normal-edge | standard]" >&2
    exit 1
    ;;
esac

before="$(python3 -I "$APP_DIR/display/screen_timing.py" status)"
python3 -I "$APP_DIR/display/screen_timing.py" "$mode"

# The panel-setup service: installed by install.sh, but put it in place here too in case the
# installer hasn't run since this script arrived. It skips itself unless the old timing is in use.
unit=/etc/systemd/system/jukebox-screen-init.service
sed -e "s|@APP_DIR@|$APP_DIR|g" "$APP_DIR/deploy/systemd/jukebox-screen-init.service" >"$unit"
systemctl daemon-reload
systemctl enable jukebox-screen-init.service 2>/dev/null

if [[ "$before" != "$mode" ]]; then
  echo
  echo "Reboot to switch the screen from '$before' to '$mode': sudo reboot"
  echo "If the screen is blank or garbled afterwards, switch back over SSH with"
  echo "  sudo $APP_DIR/deploy/screen-timing.sh standard && sudo reboot"
  echo "or, on another computer, open config.txt on the SD card's boot partition and delete the"
  echo "lines between the '# >>> jukebox screen timing' markers, and the '#jukebox-screen-timing# '"
  echo "in front of the dtoverlay=vc4-kms-dpi-hyperpixel4sq line."
fi
