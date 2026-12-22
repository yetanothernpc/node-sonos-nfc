#!/usr/bin/env python3
"""Send the HyperPixel 4.0 Square's panel its setup commands, for the "old timing" screen setup.

Raspberry Pi OS's own HyperPixel driver (vc4-kms-dpi-hyperpixel4sq) sends these itself. The old
timing setup (display/screen_timing.py) uses Raspberry Pi's generic DPI driver instead, which can
use any timing but can't talk to the panel, so this sends the same commands once at boot, as
Pimoroni's old drivers did: 9-bit words, most significant bit first, bit-banged on three GPIOs.

The commands are those of Pimoroni's old square-pi4 driver (src/hyperpixel4-init.c), which are
also, word for word, the ones the kernel's driver sends (drivers/gpu/drm/panel/panel-tdo-y17p.c),
followed by "sleep out" and "display on".

Run by jukebox-screen-init.service, as root. Needs python3-libgpiod (version 2).
"""

import glob
import logging
import sys
import time

LOG = logging.getLogger("screen-init")

CS, MOSI, CLK = "GPIO18", "GPIO26", "GPIO27"
HALF_BIT_S = 50e-6  # about 10 kHz; the panel is happy with anything up to 100 kHz or so
WAIT = None  # in COMMANDS: pause for the panel to wake
WAIT_S = 0.12

# 0x0nn is a command and 0x1nn its data.
COMMANDS = [
    0x0ff, 0x1ff, 0x198, 0x106, 0x104, 0x101, 0x008, 0x110,
    0x021, 0x109, 0x030, 0x102, 0x031, 0x100, 0x040, 0x110,
    0x041, 0x155, 0x042, 0x102, 0x043, 0x109, 0x044, 0x107,
    0x050, 0x178, 0x051, 0x178, 0x052, 0x100, 0x053, 0x16d,
    0x060, 0x107, 0x061, 0x100, 0x062, 0x108, 0x063, 0x100,
    0x0a0, 0x100, 0x0a1, 0x107, 0x0a2, 0x10c, 0x0a3, 0x10b,
    0x0a4, 0x103, 0x0a5, 0x107, 0x0a6, 0x106, 0x0a7, 0x104,
    0x0a8, 0x108, 0x0a9, 0x10c, 0x0aa, 0x113, 0x0ab, 0x106,
    0x0ac, 0x10d, 0x0ad, 0x119, 0x0ae, 0x110, 0x0af, 0x100,
    0x0c0, 0x100, 0x0c1, 0x107, 0x0c2, 0x10c, 0x0c3, 0x10b,
    0x0c4, 0x103, 0x0c5, 0x107, 0x0c6, 0x107, 0x0c7, 0x104,
    0x0c8, 0x108, 0x0c9, 0x10c, 0x0ca, 0x113, 0x0cb, 0x106,
    0x0cc, 0x10d, 0x0cd, 0x118, 0x0ce, 0x110, 0x0cf, 0x100,
    0x0ff, 0x1ff, 0x198, 0x106, 0x104, 0x106, 0x000, 0x120,
    0x001, 0x10a, 0x002, 0x100, 0x003, 0x100, 0x004, 0x101,
    0x005, 0x101, 0x006, 0x198, 0x007, 0x106, 0x008, 0x101,
    0x009, 0x180, 0x00a, 0x100, 0x00b, 0x100, 0x00c, 0x101,
    0x00d, 0x101, 0x00e, 0x100, 0x00f, 0x100, 0x010, 0x1f0,
    0x011, 0x1f4, 0x012, 0x101, 0x013, 0x100, 0x014, 0x100,
    0x015, 0x1c0, 0x016, 0x108, 0x017, 0x100, 0x018, 0x100,
    0x019, 0x100, 0x01a, 0x100, 0x01b, 0x100, 0x01c, 0x100,
    0x01d, 0x100, 0x020, 0x101, 0x021, 0x123, 0x022, 0x145,
    0x023, 0x167, 0x024, 0x101, 0x025, 0x123, 0x026, 0x145,
    0x027, 0x167, 0x030, 0x111, 0x031, 0x111, 0x032, 0x100,
    0x033, 0x1ee, 0x034, 0x1ff, 0x035, 0x1bb, 0x036, 0x1aa,
    0x037, 0x1dd, 0x038, 0x1cc, 0x039, 0x166, 0x03a, 0x177,
    0x03b, 0x122, 0x03c, 0x122, 0x03d, 0x122, 0x03e, 0x122,
    0x03f, 0x122, 0x040, 0x122, 0x052, 0x110, 0x053, 0x110,
    0x0ff, 0x1ff, 0x198, 0x106, 0x104, 0x107, 0x018, 0x11d,
    0x017, 0x122, 0x002, 0x177, 0x026, 0x1b2, 0x0e1, 0x179,
    0x0ff, 0x1ff, 0x198, 0x106, 0x104, 0x100, 0x03a, 0x160,
    0x035, 0x100, 0x011, 0x100, WAIT, 0x029, 0x100, WAIT,
]  # fmt: skip


def send(commands, write, sleep=time.sleep):
    """Bit-bang the commands. write(pin, high) sets one pin; it's called with the pins as
    CS, MOSI and CLK. The panel reads MOSI as the clock rises, with CS held low for each word."""
    for word in commands:
        if word is WAIT:
            sleep(WAIT_S)
            continue
        write(CS, False)
        for bit in range(8, -1, -1):
            write(MOSI, bool(word >> bit & 1))
            write(CLK, False)
            sleep(HALF_BIT_S)
            write(CLK, True)
            sleep(HALF_BIT_S)
        write(MOSI, False)
        write(CS, True)


def find_chip(gpiod):
    """The GPIO chip with the Pi's header pins on it (its lines are named GPIO0, GPIO1...)."""
    for path in sorted(glob.glob("/dev/gpiochip*")):
        try:
            with gpiod.Chip(path) as chip:
                return path, {name: chip.line_offset_from_id(name) for name in (CS, MOSI, CLK)}
        except (OSError, ValueError, KeyError):
            continue
    raise OSError("no GPIO chip has lines named %s, %s and %s" % (CS, MOSI, CLK))


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        import gpiod  # pylint: disable=import-outside-toplevel
        from gpiod.line import Bias, Direction, Value  # pylint: disable=import-outside-toplevel
    except ImportError as err:
        LOG.error("Needs python3-libgpiod version 2 (sudo apt install python3-libgpiod): %s", err)
        return 1
    try:
        path, offsets = find_chip(gpiod)
        output = gpiod.LineSettings(direction=Direction.OUTPUT, output_value=Value.ACTIVE)
        with gpiod.request_lines(path, consumer="jukebox-screen-init",
                                 config={tuple(offsets.values()): output}) as lines:
            started = time.monotonic()
            send(COMMANDS, lambda pin, high: lines.set_value(
                offsets[pin], Value.ACTIVE if high else Value.INACTIVE))
            # Leave the pins as the kernel's HyperPixel driver does: chip select and clock held
            # high by pull-ups, so nothing on them can be mistaken for a command.
            lines.reconfigure_lines({
                (offsets[CS], offsets[CLK]): gpiod.LineSettings(direction=Direction.INPUT,
                                                                bias=Bias.PULL_UP),
                offsets[MOSI]: gpiod.LineSettings(direction=Direction.INPUT,
                                                  bias=Bias.DISABLED),
            })
    except OSError as err:
        LOG.error("Couldn't set up the screen's panel: %s", err)
        return 1
    LOG.info("Sent the screen's panel its %d setup words in %.1fs",
             sum(word is not WAIT for word in COMMANDS), time.monotonic() - started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
