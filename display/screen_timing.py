#!/usr/bin/env python3
"""Switch the HyperPixel 4.0 Square between Raspberry Pi OS's own driver and the timing of
Pimoroni's old (pre-2022) driver, by editing config.txt. Run through deploy/screen-timing.sh.

  standard         Raspberry Pi OS's driver: dtoverlay=vc4-kms-dpi-hyperpixel4sq
  old              the old driver's timing, including its inverted pixel clock edge
  old-normal-edge  the old driver's timing, but today's clock edge
  status           print which of these config.txt uses

The old timing uses Raspberry Pi's generic DPI overlay, which can't send the panel its setup
commands, so jukebox-screen-init.service (display/screen_init.py) does that at boot. The
generic overlay also lacks the HyperPixel overlay's I2C bus on GPIO 10 and 11, which the buttons
use, so that's added with the i2c-gpio overlay.

The original line is kept, commented out, and put back by "standard"; everything added sits
between two marker lines.

Old driver (square-pi4):  dpi_timings=720 0 15 15 15 720 0 10 10 10 0 0 0 60 0 35113500 6
                          dpi_output_format=0x7f226: BGR666 high pins, inverted pixel clock,
                          hsync and vsync active low
Raspberry Pi OS's driver: 36.72 MHz, horizontal 20/20/40, vertical 15/15/15, hsync active low,
                          vsync active high, normal clock edge (panel-tdo-y17p.c)
"""

import argparse
import os
import re
import shutil
import sys
import time

START = "# >>> jukebox screen timing (deploy/screen-timing.sh adds and removes this)"
END = "# <<< jukebox screen timing"
OFF = "#jukebox-screen-timing# "
HYPERPIXEL = re.compile(r"^\s*dtoverlay=vc4-kms-dpi-hyperpixel4sq\b")
CONFIGS = ("/boot/firmware/config.txt", "/boot/config.txt")
MODES = ("standard", "old", "old-normal-edge")

# One dtparam per line after the dtoverlay: config.txt lines can't be very long.
OLD_TIMING = [
    "dtoverlay=vc4-kms-dpi-generic",
    "dtparam=clock-frequency=35113500",
    "dtparam=hactive=720,hfp=15,hsync=15,hbp=15",
    "dtparam=vactive=720,vfp=10,vsync=10,vbp=10",
    "dtparam=hsync-invert,vsync-invert",
    "dtparam=bgr666-padhi,width-mm=72,height-mm=72",
    "dtparam=backlight-gpio=19",
]
INVERTED_EDGE = "dtparam=pixclk-invert"
BUTTONS_BUS = "dtoverlay=i2c-gpio,i2c_gpio_sda=10,i2c_gpio_scl=11,i2c_gpio_delay_us=4"


def block(mode):
    lines = [START, "[all]"] + OLD_TIMING
    if mode == "old":
        lines.append(INVERTED_EDGE)
    return lines + [BUTTONS_BUS, "dtoverlay=", END]


def current(text):
    """Which mode config.txt is in, or None if it has neither our block nor the HyperPixel line."""
    lines = text.splitlines()
    if START in lines:
        return "old" if INVERTED_EDGE in lines else "old-normal-edge"
    if any(HYPERPIXEL.match(line) for line in lines):
        return "standard"
    return None


def apply(text, mode):
    """Return config.txt's text switched to the mode."""
    if mode not in MODES:
        raise ValueError("mode must be one of " + ", ".join(MODES))
    if current(text) is None:
        raise ValueError("config.txt has no dtoverlay=vc4-kms-dpi-hyperpixel4sq line: set the "
                         "screen up as Pimoroni describe first")
    lines, skipping = [], False
    for line in text.splitlines():
        if line == START:
            skipping = True
        elif skipping:
            skipping = line != END
        else:
            lines.append(line[len(OFF):] if line.startswith(OFF) else line)
    while lines and not lines[-1].strip():
        lines.pop()
    if mode != "standard":
        lines = [OFF + line if HYPERPIXEL.match(line) else line for line in lines]
        lines += [""] + block(mode)
    return "\n".join(lines) + "\n"


def find_config():
    for path in CONFIGS:
        if os.path.isfile(path):
            return path
    raise OSError("can't find config.txt in " + " or ".join(CONFIGS))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("mode", nargs="?", choices=MODES + ("status", "uses-old-timing"),
                        default="status",
                        help="status prints the current mode; uses-old-timing answers through "
                        "its exit status (0 yes, 1 no), for jukebox-screen-init.service")
    parser.add_argument("--config", help="config.txt to edit (default: found automatically)")
    args = parser.parse_args(argv)
    try:
        path = args.config or find_config()
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if args.mode == "status":
            print(current(text) or "unknown")
            return 0
        if args.mode == "uses-old-timing":
            return 0 if current(text) in ("old", "old-normal-edge") else 1
        new = apply(text, args.mode)
        if new != text:
            backup = "%s.before-screen-timing-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(path, backup)
            with open(path + ".new", "w", encoding="utf-8") as f:
                f.write(new)
                f.flush()
                os.fsync(f.fileno())
            os.replace(path + ".new", path)
            print("Saved %s (the old one is %s)" % (path, backup))
        else:
            print("%s is already set to %s" % (path, args.mode))
    except (OSError, ValueError) as err:
        print("screen-timing: %s" % err, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
